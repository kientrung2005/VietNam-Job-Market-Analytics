import argparse
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from botocore.exceptions import BotoCoreError, ClientError
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from src.storage.minio_client import MinIOStorageClient


DEFAULT_LISTING_URL = "https://careerviet.vn/viec-lam/tat-ca-viec-lam-trang-1-vi.html"
CHECKPOINT_PREFIX = "checkpoints/"
HOSTS = {"careerviet.vn", "www.careerviet.vn"}
DETAIL_PATH = re.compile(
    r"^/(?:vi/|en/)?(?:tim-viec-lam|search-job)/[^/]+\.([a-f0-9]{8})(?:\.html)?/?$",
    re.IGNORECASE,
)
PAGE_NUMBER = re.compile(r"-trang-(\d+)(?=-[a-z]{2}\.html$)", re.IGNORECASE)
LISTING_PAGE_COUNT = re.compile(
    rb'\\?"metadata\\?"\s*:\s*\{[^{}]*?\\?"pageCount\\?"\s*:\s*([0-9]+)\s*[,}]'
)
VIETNAM_TZ = timezone(timedelta(hours=7))


def clean_text(value):
    if isinstance(value, str):
        return " ".join(value.split()) or None
    return None


def vietnamese_date(value):
    if not isinstance(value, str):
        return None
    try:
        if re.match(r"^\d{4}-\d{2}-\d{2}(?:$|[T ])", value):
            return date.fromisoformat(value[:10]).isoformat()
        if re.fullmatch(r"\d{2}[/-]\d{2}[/-]\d{4}", value):
            return datetime.strptime(value.replace("-", "/"), "%d/%m/%Y").date().isoformat()
    except ValueError:
        return None
    return None


def detail_url(url):
    parts = urlsplit(url)
    match = DETAIL_PATH.fullmatch(parts.path)
    if parts.scheme != "https" or parts.hostname not in HOSTS or not match:
        return None
    return match[1].upper(), f"https://careerviet.vn{parts.path.rstrip('/')}"


def job_posting_schema(soup):
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            parsed = json.loads(script.string or script.get_text())
        except (TypeError, ValueError):
            continue
        pending = parsed if isinstance(parsed, list) else [parsed]
        for node in pending:
            if not isinstance(node, dict):
                continue
            node_type = node.get("@type")
            if node_type == "JobPosting" or (
                isinstance(node_type, list) and "JobPosting" in node_type
            ):
                return node
            if isinstance(node.get("@graph"), list):
                pending.extend(node["@graph"])
    return {}


def labelled_values(soup):
    values = {}
    for label in soup.select(".detail-box strong, .detail-box dt, .detail-box th"):
        key = clean_text(label.get_text(" "))
        value_tag = label.find_next_sibling(["p", "dd", "td", "span"])
        if key and value_tag:
            value = clean_text(value_tag.get_text(" "))
            if value:
                values.setdefault(key.rstrip(":").lower(), value)
    return values


def names(value):
    items = value if isinstance(value, list) else [value]
    result = []
    for item in items:
        if isinstance(item, dict):
            item = item.get("name")
        text = clean_text(item)
        if text:
            result.extend(part.strip() for part in re.split(r"[,;]", text) if part.strip())
    return list(dict.fromkeys(result)) or None


def job_locations(schema, soup, fields):
    locations = schema.get("jobLocation")
    locations = locations if isinstance(locations, list) else [locations]
    cities = []
    for location in locations:
        address = location.get("address") if isinstance(location, dict) else None
        if isinstance(address, dict):
            city = clean_text(address.get("addressRegion") or address.get("addressLocality"))
            if city:
                cities.append(city)
    if not cities:
        cities = [
            text for tag in soup.select(".detail-box .map a")
            if (text := clean_text(tag.get_text(" ")))
        ]
    return list(dict.fromkeys(cities)) or names(fields.get("địa điểm"))


def salary_text(value):
    if isinstance(value, str):
        return clean_text(value)
    if not isinstance(value, dict) or not isinstance(value.get("value"), dict):
        return None
    bounds = value["value"]
    amounts = [bounds[key] for key in ("minValue", "maxValue") if bounds.get(key) is not None]
    if not amounts and bounds.get("value") is not None:
        amounts = [bounds["value"]]
    if not amounts:
        return None
    amount = " - ".join(map(str, amounts))
    parts = (amount, value.get("currency"), bounds.get("unitText"))
    return " ".join(str(part) for part in parts if part)


def parse_job(html, url, crawled_at):
    target = detail_url(url)
    if target is None:
        raise ValueError(f"Invalid CareerViet job URL: {url}")
    source_job_id, canonical_url = target
    soup = BeautifulSoup(html, "html.parser")
    schema = job_posting_schema(soup)
    fields = labelled_values(soup)
    heading = soup.select_one(".job-desc h1, h1.title")
    company_link = soup.select_one(".job-desc h1 + a, a.employer.job-company-name")
    organization = schema.get("hiringOrganization")
    title = clean_text(schema.get("title"))
    if not title and heading:
        title = clean_text(heading.get_text(" "))
    company = clean_text(organization.get("name")) if isinstance(organization, dict) else None
    if not company and company_link:
        company = clean_text(company_link.get_text(" "))
    if not title or not company:
        raise ValueError(f"Could not find a job title and company for {canonical_url}")

    experience = schema.get("experienceRequirements")
    if isinstance(experience, dict):
        months = experience.get("monthsOfExperience")
        experience = f"{months} tháng" if months is not None else None
    education = schema.get("educationRequirements")
    if isinstance(education, dict):
        education = education.get("credentialCategory")
    employment_types = names(schema.get("employmentType"))
    employment = fields.get("hình thức") or (", ".join(employment_types) if employment_types else None)
    vacancies = fields.get("số lượng tuyển") or schema.get("totalJobOpenings")
    vacancies = int(vacancies) if str(vacancies).isdecimal() else None
    tags = [tag.get_text(" ") for tag in soup.select(".job-tags li")]

    return {
        "source": "careerviet",
        "source_job_id": source_job_id,
        "job_title": title,
        "company_name": company,
        "job_category": names(fields.get("ngành nghề") or schema.get("occupationalCategory")),
        "location": job_locations(schema, soup, fields),
        "salary_raw": fields.get("lương") or salary_text(schema.get("baseSalary")),
        "experience_raw": fields.get("kinh nghiệm") or clean_text(experience),
        "employment_type": employment,
        "education": fields.get("bằng cấp") or clean_text(education),
        "vacancy_count": vacancies,
        "skills": names(tags or schema.get("skills")),
        "posted_date": vietnamese_date(schema.get("datePosted") or fields.get("ngày đăng")),
        "updated_date": vietnamese_date(fields.get("ngày cập nhật")),
        "expired_date": vietnamese_date(schema.get("validThrough") or fields.get("hết hạn nộp")),
        "job_url": canonical_url,
        "crawled_at": crawled_at.isoformat(timespec="seconds"),
    }


def fetch_html(session, url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in HOSTS:
        raise ValueError(f"Only HTTPS CareerViet URLs are supported: {url}")
    for retry_delay in (2, 4, None):
        try:
            response = session.get(url, timeout=(5, 20))
            break
        except (requests.ConnectionError, requests.Timeout) as error:
            if retry_delay is None:
                raise
            print(f"{type(error).__name__} for {url}. Retrying in {retry_delay}s...", flush=True)
            time.sleep(retry_delay)
    response.raise_for_status()
    if urlsplit(response.url).hostname not in HOSTS:
        raise ValueError("CareerViet redirected the request outside its website")
    return response.content


def next_listing_url(soup, current_url, next_number):
    current_path = urlsplit(current_url).path.rstrip("/")
    listing_path = PAGE_NUMBER.sub("", current_path).casefold()
    if listing_path == "/viec-lam":
        listing_path = "/viec-lam/tat-ca-viec-lam-vi.html"

    for link in soup.select("a[href]"):
        target = urljoin(current_url, link["href"])
        parts = urlsplit(target)
        if parts.scheme != "https" or parts.hostname not in HOSTS:
            continue
        target_path = parts.path.rstrip("/")
        page = PAGE_NUMBER.search(target_path)
        if (
            page
            and int(page[1]) == next_number
            and PAGE_NUMBER.sub("", target_path).casefold() == listing_path
        ):
            return target.split("#", 1)[0]
    return None


def listing_job_links(session, listing_url, pages):
    start = PAGE_NUMBER.search(urlsplit(listing_url).path.rstrip("/"))
    first_page = int(start[1]) if start else 1
    last_page = first_page + pages - 1 if pages is not None else None
    total_pages = None
    for page_number in count(first_page):
        html = fetch_html(session, listing_url)
        time.sleep(1)
        reported_pages = LISTING_PAGE_COUNT.search(html)
        if reported_pages:
            total_pages = int(reported_pages[1])
        if page_number == first_page or page_number % 10 == 0:
            total = f"/{total_pages}" if total_pages is not None else ""
            print(f"Read CareerViet listing page {page_number}{total}", flush=True)

        soup = BeautifulSoup(html, "html.parser")
        for link in soup.select("a[href]"):
            match = detail_url(urljoin(listing_url, link["href"]))
            if match:
                yield match

        if page_number == last_page or (total_pages is not None and page_number >= total_pages):
            return

        listing_url = next_listing_url(soup, listing_url, page_number + 1)
        if listing_url is None:
            if total_pages is not None:
                raise ValueError(f"Missing link after CareerViet listing page {page_number} of {total_pages}")
            return


def collect_job_urls(session, urls, *, pages, limit):
    candidates = {}
    for url in urls:
        direct = detail_url(url)
        links = [direct] if direct else listing_job_links(session, url, pages)
        for job_id, job_url in links:
            candidates.setdefault(job_id, job_url)
            if limit is not None and len(candidates) >= limit:
                return list(candidates.values())
    return list(candidates.values())


def crawl_jobs(urls, limit=None, *, pages=1, checkpoint=None):
    if checkpoint is None:
        checkpoint = {"job_urls": [], "completed": {}}
    completed = checkpoint["completed"]
    with requests.Session() as session:
        session.headers["User-Agent"] = "VietNam-Job-Market-Analytics/0.1"
        job_urls = checkpoint["job_urls"]
        if job_urls:
            print(f"Resuming CareerViet crawl at {len(completed)}/{len(job_urls)} jobs", flush=True)
        else:
            print("Collecting CareerViet job links...", flush=True)
            job_urls = collect_job_urls(session, urls, pages=pages, limit=limit)
            if not job_urls:
                raise ValueError("No CareerViet job links found in the supplied pages")
            checkpoint["job_urls"] = job_urls

        total_jobs = len(job_urls)
        print(f"Fetching {total_jobs} CareerViet job details...", flush=True)
        for job_number, url in enumerate(job_urls, start=1):
            if url in completed:
                continue
            if completed:
                time.sleep(1)
            try:
                html = fetch_html(session, url)
                completed[url] = parse_job(html, url, datetime.now(timezone.utc))
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code not in (404, 410):
                    raise
                print(f"Skipping unavailable CareerViet job {url}", flush=True)
                completed[url] = None
            if job_number % 100 == 0 or job_number == total_jobs:
                print(f"Processed {job_number}/{total_jobs} CareerViet job links", flush=True)
    return [record for record in completed.values() if record is not None]


def main():
    parser = argparse.ArgumentParser(description="Collect CareerViet job postings into MinIO.")
    parser.add_argument(
        "urls", nargs="*", help="CareerViet listing or job detail URLs (default: all jobs listing)"
    )
    parser.add_argument(
        "--pages",
        type=int,
        help="Maximum pages per listing URL (default: all available pages with no URL, 1 with a URL)",
    )
    parser.add_argument("--limit", type=int, help="Optional maximum number of unique jobs")
    parser.add_argument("--resume", metavar="CHECKPOINT_KEY", help="Resume a saved CareerViet crawl")
    args = parser.parse_args()
    if args.pages is not None and args.pages < 1:
        parser.error("--pages must be a positive integer")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be a positive integer")
    if args.resume and (args.urls or args.pages is not None or args.limit is not None):
        parser.error("--resume already uses the saved job links")
    if args.resume and not args.resume.startswith(f"{CHECKPOINT_PREFIX}source=careerviet/"):
        parser.error("--resume requires a CareerViet checkpoint key")

    urls = args.urls or [DEFAULT_LISTING_URL]
    pages = args.pages
    if pages is None and args.urls:
        pages = 1

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    started_at = datetime.now(VIETNAM_TZ)
    crawl_date = started_at.date().isoformat()
    object_name = f"careerviet_{started_at:%Y%m%d_%H%M%S_%f}.json"
    object_key = f"source=careerviet/crawl_date={crawl_date}/{object_name}"
    checkpoint_key = args.resume or f"{CHECKPOINT_PREFIX}{object_key}"
    object_key = checkpoint_key.removeprefix(CHECKPOINT_PREFIX)
    checkpoint = None
    try:
        storage = MinIOStorageClient()
        checkpoint = storage.download_json(checkpoint_key) if args.resume else {"job_urls": [], "completed": {}}
        records = crawl_jobs(urls, args.limit, pages=pages, checkpoint=checkpoint)
        if not records:
            raise ValueError("No CareerViet job details were collected")
        print(f"Uploading {len(records)} jobs to MinIO...", flush=True)
        uri = storage.upload_json(object_key, records)
    except (requests.RequestException, BotoCoreError, ClientError, KeyError, ValueError, KeyboardInterrupt) as error:
        if checkpoint and checkpoint.get("job_urls"):
            try:
                storage.upload_json(checkpoint_key, checkpoint)
                print(
                    f"Resume with python -m src.crawlers.careerviet_crawler --resume {checkpoint_key}",
                    file=sys.stderr,
                )
            except (BotoCoreError, ClientError) as save_error:
                print(f"Could not save CareerViet progress ({save_error})", file=sys.stderr)
        parser.exit(1, f"CareerViet crawl stopped ({str(error) or 'interrupted'})\n")
    print(f"Saved {len(records)} jobs to {uri}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
