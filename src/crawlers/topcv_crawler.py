import argparse
import re
import time
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import requests
from botocore.exceptions import BotoCoreError, ClientError
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from src.storage.minio_client import MinIOStorageClient
from src.utils.job_posting import (
    VIETNAM_TZ,
    clean_text,
    job_posting_schema,
    names,
    request_html,
    salary_text,
    vietnamese_date,
)


LISTING_URL = "https://www.topcv.vn/tim-viec-lam-moi-nhat"
HOSTS = {"topcv.vn", "www.topcv.vn"}
DETAIL_PATH = re.compile(r"/(?:viec-lam/[^/]+/|brand/[^/]+/tuyen-dung/[^/]+-j)(\d+)\.html")
DETAIL_LABELS = ".list-info__content__title, .box-job-information-general-info-list__item--content-title"


def job_fields(soup):
    fields = {}
    for label in soup.select(DETAIL_LABELS):
        key = label.get_text(" ", strip=True).rstrip(":").casefold()
        value = label.find_next_sibling()
        if key and value is not None:
            fields.setdefault(key, clean_text(value.get_text(" ")))
    return fields


def job_locations(schema):
    locations = schema.get("jobLocation") or []
    if isinstance(locations, dict):
        locations = [locations]
    addresses = [place.get("address") for place in locations if isinstance(place, dict)]
    return names([
        address.get("addressRegion") or address.get("addressLocality")
        for address in addresses if isinstance(address, dict)
    ])


def parse_job(html, job_id, url, crawled_at):
    soup = BeautifulSoup(html, "html.parser")
    schema = job_posting_schema(soup)
    fields = job_fields(soup)
    employer = schema.get("hiringOrganization") or {}
    company = clean_text(employer.get("name")) if isinstance(employer, dict) else None
    title = clean_text(schema.get("title"))
    if not title or not company:
        raise ValueError(f"TopCV job {job_id} has no title or employer in its structured data")

    experience = schema.get("experienceRequirements")
    if isinstance(experience, dict):
        months = experience.get("monthsOfExperience")
        experience = f"{months} tháng" if months is not None else None
    education = schema.get("educationRequirements")
    if isinstance(education, dict):
        education = education.get("credentialCategory")
    vacancies = re.match(r"\d+", str(schema.get("totalJobOpenings") or fields.get("số lượng tuyển")))

    return {
        "source": "topcv",
        "source_job_id": job_id,
        "job_title": title,
        "company_name": company,
        "job_category": names(schema.get("industry") or fields.get("ngành nghề")),
        "location": job_locations(schema) or names(fields.get("địa điểm")),
        "salary_raw": fields.get("mức lương") or salary_text(schema.get("baseSalary")),
        "experience_raw": fields.get("kinh nghiệm") or clean_text(experience),
        "employment_type": ", ".join(names(schema.get("employmentType")) or []) or fields.get("hình thức làm việc"),
        "education": fields.get("học vấn") or fields.get("trình độ học vấn") or clean_text(education),
        "vacancy_count": int(vacancies[0]) if vacancies else None,
        "skills": names(schema.get("skills")),
        "posted_date": vietnamese_date(schema.get("datePosted")),
        "updated_date": vietnamese_date(schema.get("dateModified")),
        "expired_date": vietnamese_date(schema.get("validThrough")),
        "job_url": url,
        "crawled_at": crawled_at.isoformat(timespec="seconds"),
    }


def listing_job_links(session, pages):
    listing_url = LISTING_URL
    listing_path = urlsplit(LISTING_URL).path
    seen = set()
    for page_number in count(1):
        html = request_html(session, listing_url, HOSTS, "TopCV")
        soup = BeautifulSoup(html, "html.parser")
        links = soup.select(".title a[href]")
        if not links:
            raise ValueError(f"No job links found on TopCV listing page {page_number}")
        print(f"Read TopCV listing page {page_number}", flush=True)
        for link in links:
            parts = urlsplit(urljoin(listing_url, link["href"]))
            match = DETAIL_PATH.fullmatch(parts.path)
            if parts.scheme == "https" and parts.hostname in HOSTS and match and match[1] not in seen:
                seen.add(match[1])
                yield match[1], urlunsplit(parts._replace(query="", fragment=""))

        next_link = soup.select_one('a[rel~="next"]')
        if page_number == pages or next_link is None:
            return
        href = next_link.get("data-href") or next_link.get("href") or ""
        listing_url = urljoin(listing_url, href)
        next_page = urlsplit(listing_url)
        if next_page.path != listing_path or parse_qs(next_page.query).get("page") != [str(page_number + 1)]:
            raise ValueError(f"Invalid next link after TopCV listing page {page_number}")
        time.sleep(1)


def crawl_jobs(*, pages=None, limit=None):
    records = []
    with requests.Session() as session:
        session.headers["User-Agent"] = "VietNam-Job-Market-Analytics/0.1"
        for job_id, url in listing_job_links(session, pages):
            time.sleep(1)
            try:
                html = request_html(session, url, HOSTS, "TopCV")
            except requests.HTTPError as error:
                if error.response is not None and error.response.status_code in (404, 410):
                    print(f"Skipping unavailable TopCV job {job_id}", flush=True)
                    continue
                raise
            records.append(parse_job(html, job_id, url, datetime.now(timezone.utc)))
            if len(records) % 100 == 0:
                print(f"Read {len(records)} TopCV job details", flush=True)
            if limit is not None and len(records) >= limit:
                break
    return records


def main():
    parser = argparse.ArgumentParser(description="Collect TopCV job postings into MinIO.")
    parser.add_argument("--pages", type=int, help="Maximum pages (default: follow TopCV pagination)")
    parser.add_argument("--limit", type=int, help="Maximum number of jobs")
    args = parser.parse_args()
    if any(value is not None and value < 1 for value in (args.pages, args.limit)):
        parser.error("--pages and --limit must be positive")

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    started = datetime.now(VIETNAM_TZ)
    object_key = f"source=topcv/crawl_date={started.date()}/topcv_{started:%Y%m%d_%H%M%S_%f}.json"
    try:
        storage = MinIOStorageClient()
        records = crawl_jobs(pages=args.pages, limit=args.limit)
        if not records:
            raise ValueError("No TopCV job records collected")
        uri = storage.upload_json(object_key, records)
    except (requests.RequestException, BotoCoreError, ClientError, KeyError, ValueError) as error:
        parser.exit(1, f"TopCV crawl failed ({error})\n")
    print(f"Saved {len(records)} jobs to {uri}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
