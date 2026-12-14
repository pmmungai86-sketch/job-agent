#!/usr/bin/env python3
"""Credential-free job checker.

Pulls recent jobs from LinkedIn's public guest search (no login) and keyless
remote-job boards. LinkedIn search-level filters are not reliable, so every
LinkedIn job is verified on its own job page: workplace type (Remote /
Hybrid / On-site), the real apply method (Easy Apply vs external site), and
the external apply URL when one exists. Only verified-remote jobs reach the
dashboard. Results are deduped by job id and written to data/ for the
dashboard.
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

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
LINKEDIN_JOB_URL = "https://www.linkedin.com/jobs/view/{job_id}/"
REMOTIVE_URL = "https://remotive.com/api/remote-jobs"

WORKPLACE_TOKENS = {
    "remote": True,
    "hybrid": False,
    "on-site": False,
    "onsite": False,
}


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


def fetch_linkedin_search(keyword, location, hours, easy_only, start=0):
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
        return None, f"request failed: {exc}"
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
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
                "remote": None,
                "verified": False,
                "verify_attempts": 0,
                "apply_url": "",
                "source": "linkedin",
                "keywords": [keyword],
                "found_at": now_iso(),
            }
        )
    return jobs


def extract_job_details(soup):
    """Return (remote, easy_apply, apply_url) — any may be None/'' if unknown."""
    remote = None
    easy_apply = None
    apply_url = ""

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        objs = data if isinstance(data, list) else [data]
        if any(
            isinstance(o, dict) and o.get("jobLocationType") == "TELECOMMUTE"
            for o in objs
        ):
            remote = True

    for node in soup.find_all(string=True):
        token = node.strip().lower()
        if token in WORKPLACE_TOKENS:
            parent = node.find_parent()
            parent_text = parent.get_text(" ", strip=True) if parent else ""
            if len(parent_text) <= 80:
                remote = WORKPLACE_TOKENS[token]
                break

    for btn in soup.find_all(["button", "a"]):
        label = btn.get_text(" ", strip=True)
        if not label or len(label) > 60:
            continue
        lowered = label.lower()
        href = (btn.get("href") or "").strip()
        if lowered == "easy apply" and easy_apply is None:
            easy_apply = True
        elif "apply" in lowered and easy_apply is None:
            if href:
                domain = href.split("/")[2] if href.startswith("http") and len(href.split("/")) > 2 else ""
                if domain and "linkedin.com" not in domain:
                    easy_apply = False
                    apply_url = href
                elif "linkedin.com" in domain and "/jobs/view/" not in href:
                    easy_apply = False
            elif lowered in ("apply", "apply on company website", "continue to apply"):
                easy_apply = False

    return remote, easy_apply, apply_url


def verify_job(job):
    job_id = job["id"]
    if not job_id.startswith("li-"):
        return job, None
    url = LINKEDIN_JOB_URL.format(job_id=job_id[3:])
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
    except requests.RequestException as exc:
        job["verify_attempts"] = job.get("verify_attempts", 0) + 1
        return job, f"request failed: {exc}"
    if resp.status_code == 429:
        return job, "429"
    if resp.status_code != 200:
        job["verify_attempts"] = job.get("verify_attempts", 0) + 1
        return job, f"HTTP {resp.status_code}"

    soup = BeautifulSoup(resp.text, "html.parser")
    remote, easy_apply, apply_url = extract_job_details(soup)
    if remote is not None:
        job["remote"] = remote
    if easy_apply is not None:
        job["easy_apply"] = easy_apply
    if apply_url:
        job["apply_url"] = apply_url
    job["verified"] = remote is not None
    job["verify_attempts"] = job.get("verify_attempts", 0) + 1
    return job, None


def fetch_remotive(keyword):
    try:
        resp = requests.get(
            REMOTIVE_URL,
            params={"search": keyword, "limit": 30},
            headers=HEADERS,
            timeout=30,
        )
    except requests.RequestException as exc:
        return [], f"request failed: {exc}"
    if resp.status_code != 200:
        return [], f"HTTP {resp.status_code}"
    try:
        payload = resp.json()
    except ValueError:
        return [], "invalid JSON"

    us_markers = ("united states", "usa", "us only", "us remote", "anywhere")
    jobs = []
    for item in payload.get("jobs", []):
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
                "title": item.get("title", ""),
                "company": item.get("company_name", ""),
                "location": candidate_type or "Remote",
                "url": url,
                "posted_at": parse_iso(item.get("publication_date", "")),
                "easy_apply": False,
                "remote": True,
                "verified": True,
                "verify_attempts": 0,
                "apply_url": "",
                "source": "remotive",
                "keywords": [keyword],
                "found_at": now_iso(),
            }
        )
    return jobs, None


def load_jobs():
    if JOBS_FILE.exists():
        try:
            jobs = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
            if isinstance(jobs, list):
                return {job["id"]: job for job in jobs if isinstance(job, dict) and job.get("id")}
        except ValueError:
            pass
    return {}


def merge_candidate(store, candidate):
    current = store.get(candidate["id"])
    if current is None:
        store[candidate["id"]] = candidate
        return "new"
    if candidate.get("easy_apply") and not current.get("easy_apply"):
        current["easy_apply"] = True
    if candidate.get("remote") is True and current.get("remote") is None:
        current["remote"] = True
        current["verified"] = True
    for keyword in candidate.get("keywords", []):
        if keyword not in current.setdefault("keywords", []):
            current["keywords"].append(keyword)
    return "existing"


def main():
    hours = int(CONFIG.get("posted_within_hours", 24))
    location = CONFIG.get("location", "United States")
    keywords = CONFIG.get("keywords", [])
    max_pages = max(1, int(CONFIG.get("max_pages_per_keyword", 8)))
    verify_max = max(0, int(CONFIG.get("verify_max", 60)))

    errors = []
    counts = {}
    store = load_jobs()
    total_new = 0

    for keyword in keywords:
        keyword_seen = 0
        candidates = {}
        for easy_only in (True, False):
            for page in range(max_pages):
                html, err = fetch_linkedin_search(
                    keyword, location, hours, easy_only, start=page * 25
                )
                if err:
                    errors.append(f"[{keyword} easy={easy_only} p{page}] {err}")
                    break
                cards = parse_linkedin_cards(html, keyword, easy_apply=easy_only)
                for card in cards:
                    prev = candidates.get(card["id"])
                    if prev is None:
                        candidates[card["id"]] = card
                    elif easy_only:
                        prev["easy_apply"] = True
                keyword_seen += len(cards)
                if len(cards) < 25:
                    break
                time.sleep(1.5)
        counts[keyword] = keyword_seen

        for candidate in candidates.values():
            if merge_candidate(store, candidate) == "new":
                total_new += 1

        if CONFIG.get("include_remote_boards", False):
            remote_jobs, err = fetch_remotive(keyword)
            if err:
                errors.append(f"[{keyword} remotive] {err}")
            else:
                for job in remote_jobs:
                    if merge_candidate(store, job) == "new":
                        total_new += 1

    pending = [
        job
        for job in store.values()
        if job["source"] == "linkedin"
        and job.get("verified") is False
        and job.get("verify_attempts", 0) < 3
    ]
    pending.sort(key=lambda job: (job.get("posted_at") or job.get("found_at", "")), reverse=True)
    verified_count = 0
    rate_limited = False
    for job in pending[:verify_max]:
        if rate_limited:
            break
        job, err = verify_job(job)
        if err == "429":
            errors.append("[verify] LinkedIn rate limit reached; remaining jobs retry next run")
            rate_limited = True
        elif err:
            errors.append(f"[verify {job['id']}] {err}")
        else:
            verified_count += 1
        time.sleep(1.0)

    jobs = sorted(
        store.values(),
        key=lambda job: (job.get("posted_at") or job.get("found_at", "")),
        reverse=True,
    )
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    JOBS_FILE.write_text(
        json.dumps(jobs, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    runs = []
    if RUNS_FILE.exists():
        try:
            runs = json.loads(RUNS_FILE.read_text(encoding="utf-8"))
        except ValueError:
            runs = []
    remote_true = sum(1 for j in jobs if j.get("remote") is True)
    remote_false = sum(1 for j in jobs if j.get("remote") is False)
    runs_payload = {
        "run_at": now_iso(),
        "keywords": keywords,
        "location": location,
        "results_seen": counts,
        "new_jobs": total_new,
        "verified_this_run": verified_count,
        "remote_ok": remote_true,
        "remote_rejected": remote_false,
        "total_jobs_tracked": len(jobs),
        "errors": errors,
    }
    RUNS_FILE.write_text(
        json.dumps(runs[-49:] + [runs_payload], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print(
        f"Done. Tracked: {len(jobs)} | new: {total_new} | verified: {verified_count} "
        f"| remote: {remote_true} | rejected: {remote_false} | errors: {len(errors)}"
    )
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
