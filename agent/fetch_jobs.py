#!/usr/bin/env python3
"""Credential-free job checker.

Pulls recent jobs from LinkedIn's public guest search (no login) and,
optionally, keyless remote-job boards. Merges results with previous runs,
dedupes by job id, tags Easy Apply vs external apply, and writes
data/jobs.json + data/runs.json for the dashboard.
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
DATA_DIR = ROOT / "data"
JOBS_FILE = DATA_DIR / "jobs.json"
RUNS_FILE = DATA_DIR / "runs.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

LINKEDIN_SEARCH_URL = (
    "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
)
REMOTIVE_URL = "https://remotive.com/api/remote-jobs"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text_or(el, default=""):
    return el.get_text(strip=True) if el else default


def parse_iso(value):
    if not value:
        return ""
    try:
        return (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            .astimezone(timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        )
    except ValueError:
        return ""


def fetch_linkedin(keyword, location, hours, easy_only, start=0):
    params = {
        "keywords": keyword,
        "location": location,
        "f_TPR": f"r{hours * 3600}",
        "start": start,
    }
    if CONFIG.get("remote_only", False):
        params["f_WT"] = "2"
    if easy_only:
        params["f_AL"] = "true"
    try:
        resp = requests.get(
            LINKEDIN_SEARCH_URL, params=params, headers=HEADERS, timeout=30
        )
    except requests.RequestException as exc:
        return None, f"LinkedIn request failed: {exc}"
    if resp.status_code != 200:
        return None, f"LinkedIn returned HTTP {resp.status_code}"
    return resp.text, None


def parse_linkedin_cards(html, keyword, easy_apply):
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    for card in soup.select("li div.base-card"):
        urn = card.get("data-entity-urn", "")
        job_id = urn.rsplit(":", 1)[-1] if urn else ""
        link = card.select_one("a.base-card__full-link")
        href = link.get("href", "") if link else ""
        if not job_id or not href:
            continue
        posted_raw = ""
        time_el = card.select_one("time")
        if time_el:
            posted_raw = time_el.get("datetime", "")
        jobs.append(
            {
                "id": f"li-{job_id}",
                "title": text_or(card.select_one(".base-search-card__title")),
                "company": text_or(card.select_one(".base-search-card__subtitle")),
                "location": text_or(card.select_one(".job-search-card__location")),
                "url": href.split("?")[0],
                "posted_at": parse_iso(posted_raw),
                "easy_apply": easy_apply,
                "source": "linkedin",
                "keywords": [keyword],
                "found_at": now_iso(),
            }
        )
    return jobs


def fetch_remotive(keyword):
    try:
        resp = requests.get(
            REMOTIVE_URL,
            params={"search": keyword, "limit": 30},
            headers=HEADERS,
            timeout=30,
        )
    except requests.RequestException as exc:
        return [], f"Remotive request failed: {exc}"
    if resp.status_code != 200:
        return [], f"Remotive returned HTTP {resp.status_code}"
    try:
        payload = resp.json()
    except ValueError:
        return [], "Remotive returned invalid JSON"

    us_markers = ("united states", "usa", "us only", "us remote", "anywhere")
    jobs = []
    for item in payload.get("jobs", []):
        title = item.get("title", "")
        candidate_type = item.get("candidate_required_location", "") or ""
        if not any(marker in candidate_type.lower() for marker in us_markers):
            continue
        job_id = item.get("id")
        url = item.get("url") or item.get("job_url", "")
        if not job_id or not url:
            continue
        jobs.append(
            {
                "id": f"remotive-{job_id}",
                "title": title,
                "company": item.get("company_name", ""),
                "location": candidate_type or "Remote",
                "url": url,
                "posted_at": parse_iso(item.get("publication_date", "")),
                "easy_apply": False,
                "source": "remotive",
                "keywords": [keyword],
                "found_at": now_iso(),
            }
        )
    return jobs, None


def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return default


def merge_jobs(existing, incoming):
    by_id = {job["id"]: job for job in existing}
    new_count = 0
    for job in incoming:
        current = by_id.get(job["id"])
        if current is None:
            by_id[job["id"]] = job
            new_count += 1
            continue
        if job["easy_apply"] and not current["easy_apply"]:
            current["easy_apply"] = True
        for keyword in job["keywords"]:
            if keyword not in current["keywords"]:
                current["keywords"].append(keyword)
    return list(by_id.values()), new_count


def main():
    hours = int(CONFIG.get("posted_within_hours", 24))
    location = CONFIG.get("location", "United States")
    keywords = CONFIG.get("keywords", [])
    max_pages = max(1, int(CONFIG.get("max_pages_per_keyword", 2)))

    errors = []
    counts = {}

    easy_by_id = {}
    for keyword in keywords:
        for page in range(max_pages):
            html, err = fetch_linkedin(
                keyword, location, hours, easy_only=True, start=page * 25
            )
            if err:
                errors.append(f"[{keyword} easy-apply p{page}] {err}")
                break
            cards = parse_linkedin_cards(html, keyword, easy_apply=True)
            for job in cards:
                easy_by_id[job["id"]] = job
            if len(cards) < 25:
                break
            time.sleep(1.5)

        for page in range(max_pages):
            html, err = fetch_linkedin(
                keyword, location, hours, easy_only=False, start=page * 25
            )
            if err:
                errors.append(f"[{keyword} p{page}] {err}")
                break
            cards = parse_linkedin_cards(html, keyword, easy_apply=False)
            for job in cards:
                if job["id"] in easy_by_id:
                    job["easy_apply"] = True
            existing_jobs = load_json(JOBS_FILE, [])
            merged, new_count = merge_jobs(existing_jobs, cards)
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            JOBS_FILE.write_text(
                json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            counts[keyword] = counts.get(keyword, 0) + len(cards)
            if len(cards) < 25:
                break
            time.sleep(1.5)

        if CONFIG.get("include_remote_boards", False):
            remote_jobs, err = fetch_remotive(keyword)
            if err:
                errors.append(f"[{keyword} remotive] {err}")
            else:
                existing_jobs = load_json(JOBS_FILE, [])
                merged, _ = merge_jobs(existing_jobs, remote_jobs)
                JOBS_FILE.write_text(
                    json.dumps(merged, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                counts[keyword] = counts.get(keyword, 0) + len(remote_jobs)

    existing_jobs = load_json(JOBS_FILE, [])
    jobs, _ = merge_jobs(existing_jobs, list(easy_by_id.values()))
    jobs.sort(key=lambda job: (job.get("posted_at") or job.get("found_at", "")), reverse=True)
    JOBS_FILE.write_text(
        json.dumps(jobs, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    runs = load_json(RUNS_FILE, [])
    runs_payload = {
        "run_at": now_iso(),
        "keywords": keywords,
        "location": location,
        "results_seen": counts,
        "total_jobs_tracked": len(jobs),
        "errors": errors,
    }
    RUNS_FILE.write_text(
        json.dumps(runs[-49:] + [runs_payload], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print(
        f"Done. Tracked jobs: {len(jobs)}. "
        f"Results this run: {sum(counts.values())}. Errors: {len(errors)}"
    )
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
