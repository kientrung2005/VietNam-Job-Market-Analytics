import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests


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


def request_html(session, url, hosts, site):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in hosts:
        raise ValueError(f"Only HTTPS {site} URLs are supported: {url}")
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
    if urlsplit(response.url).hostname not in hosts:
        raise ValueError(f"{site} redirected the request outside its website")
    return response.content
