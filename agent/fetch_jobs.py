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
import re
import sys
import time
from datetime import datetime, timedelta, timezone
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

RELATIVE_AGO_RE = re.compile(r"(\d+)\s+(minute|hour|day|week)s?\s+ago", re.I)


def title_matches(title, keywords):
    if not title:
        return False
    title_l = title.lower().replace("-", " ").replace("&", " ")
    for keyword in keywords:
        tokens = [
            word
            for word in keyword.lower().replace("-", " ").split()
            if len(word) > 2
        ]
        if tokens and all(word in title_l for word in tokens):
            return True
    return False


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text_or(el, default=""):
    return el.get_text(strip=True) if el else default


def relative_to_iso(text):
    """Convert LinkedIn's '5 hours ago' card label into a real timestamp."""
    match = RELATIVE_AGO_RE.search(text or "")
    if not match:
        return ""
    amount = int(match.group(1))
    unit = match.group(2).lower()
    deltas = {
        "minute": timedelta(minutes=amount),
        "hour": timedelta(hours=amount),
        "day": timedelta(days=amount),
        "week": timedelta(weeks=amount),
    }
    return (datetime.now(timezone.utc) - deltas[unit]).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def parse_iso(value):
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return ""


def age_hours(job):
    ref = job.get("posted_at") or job.get("found_at") or ""
    if not ref:
        return 0.0
    try:
        dt = datetime.fromisoformat(ref.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


def is_stale(job, window_hours):
    if not job.get("posted_at"):
        return False
    tolerance = 24 if job.get("posted_date_only") else 0
    return age_hours(job) > window_hours + tolerance


def fetch_linkedin_search(keyword, location, hours, easy_only, start=0):
    params = {
        "keywords": keyword,
        "location": location,
        "f_TPR": f"r{hours * 3600}",
        "start": start,
    }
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
        relative_text = ""
        time_el = card.select_one("time")
        if time_el:
            posted_raw = time_el.get("datetime", "")
            relative_text = time_el.get_text(strip=True)
        posted_at = relative_to_iso(relative_text) or parse_iso(posted_raw)
        jobs.append(
            {
                "id": f"li-{job_id}",
                "title": text_or(card.select_one(".base-search-card__title")),
                "company": text_or(card.select_one(".base-search-card__subtitle")),
                "location": text_or(card.select_one(".job-search-card__location")),
                "url": href.split("?")[0],
                "posted_at": posted_at,
                "posted_date_only": not relative_text and len(posted_raw) == 10,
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
    """Return (remote, easy_apply, apply_url, date_posted).

    Each value may be None/'' if the page does not determine it. Remote comes
    from the JobPosting JSON-LD (jobLocationType == TELECOMMUTE), which guest
    pages render for both remote and non-remote jobs. Apply method comes from
    the apply-button element.
    """
    remote = None
    easy_apply = None
    apply_url = ""
    date_posted = ""

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        objs = data if isinstance(data, list) else [data]
        for obj in objs:
            if not isinstance(obj, dict):
                continue
            is_posting = (
                obj.get("@type") == "JobPosting"
                or ("title" in obj and "datePosted" in obj)
            )
            if not is_posting:
                continue
            if not date_posted and obj.get("datePosted"):
                date_posted = obj["datePosted"]
            if obj.get("jobLocationType") == "TELECOMMUTE":
                remote = True
            elif remote is None:
                remote = False

    for btn in soup.find_all(class_=lambda c: c and "apply-button" in c):
        label = btn.get_text(" ", strip=True)
        href = (btn.get("href") or "").strip()
        lowered = label.lower()
        if "easy apply" in lowered:
            if easy_apply is None:
                easy_apply = True
        elif "apply" in lowered:
            if easy_apply is None:
                easy_apply = False
            if href.startswith("http"):
                domain = href.split("/")[2] if len(href.split("/")) > 2 else ""
                if domain and "linkedin.com" not in domain and not apply_url:
                    apply_url = href

    return remote, easy_apply, apply_url, date_posted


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
    remote, easy_apply, apply_url, date_posted = extract_job_details(soup)
    if remote is not None:
        job["remote"] = remote
        job["verified"] = True
    if easy_apply is not None:
        job["easy_apply"] = easy_apply
        job["apply_verified"] = True
    if apply_url:
        job["apply_url"] = apply_url
    if date_posted:
        parsed = parse_iso(date_posted)
        if parsed:
            job["posted_at"] = parsed
            job["posted_date_only"] = len(date_posted) == 10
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
                "apply_verified": True,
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
    if current.get("posted_date_only") and candidate.get("posted_at") and not candidate.get("posted_date_only"):
        current["posted_at"] = candidate["posted_at"]
        current["posted_date_only"] = False
    return "existing"


def rotate_keywords(keywords, run_count):
    per_run = max(1, int(CONFIG.get("keywords_per_run", len(keywords))))
    if per_run >= len(keywords):
        return list(keywords)
    start = (run_count * per_run) % len(keywords)
    return [keywords[(start + i) % len(keywords)] for i in range(per_run)]


def main():
    hours = int(CONFIG.get("posted_within_hours", 24))
    location = CONFIG.get("location", "United States")
    keywords = CONFIG.get("keywords", [])
    max_pages = max(1, int(CONFIG.get("max_pages_per_keyword", 8)))

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    rotate_file = DATA_DIR / "rotate.json"
    run_count = 0
    if rotate_file.exists():
        try:
            run_count = int(json.loads(rotate_file.read_text(encoding="utf-8")).get("count", 0))
        except (ValueError, TypeError):
            run_count = 0
    active_keywords = rotate_keywords(keywords, run_count)
    rotate_file.write_text(json.dumps({"count": run_count + 1}), encoding="utf-8")
    verify_max = max(0, int(CONFIG.get("verify_max", 60)))
    strict_title = bool(CONFIG.get("strict_title_match", True))

    errors = []
    counts = {}
    store = load_jobs()
    total_new = 0

    for keyword in active_keywords:
        keyword_seen = 0
        candidates = {}
        for page in range(max_pages):
            html, err = fetch_linkedin_search(
                keyword, location, hours, easy_only=False, start=page * 25
            )
            if err and "429" in err and page == 0:
                time.sleep(120)
                html, err = fetch_linkedin_search(
                    keyword, location, hours, easy_only=False, start=0
                )
            if err:
                errors.append(f"[{keyword} p{page}] {err}")
                break
            cards = parse_linkedin_cards(html, keyword, easy_apply=False)
            for card in cards:
                if card["id"] not in candidates:
                    candidates[card["id"]] = card
            keyword_seen += len(cards)
            if len(cards) < 25:
                break
            time.sleep(2.0)
        counts[keyword] = keyword_seen

        for candidate in candidates.values():
            if is_stale(candidate, hours):
                continue
            if strict_title and not title_matches(candidate["title"], keywords):
                continue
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

    stale_ids = [
        job_id
        for job_id, job in store.items()
        if is_stale(job, hours)
    ]
    for job_id in stale_ids:
        del store[job_id]

    if strict_title:
        irrelevant_ids = [
            job_id
            for job_id, job in store.items()
            if not title_matches(job.get("title", ""), keywords)
        ]
        for job_id in irrelevant_ids:
            del store[job_id]
    else:
        irrelevant_ids = []

    pending = [
        job
        for job in store.values()
        if job["source"] == "linkedin"
        and job.get("verified") is False
        and job.get("verify_attempts", 0)
        < (3 if job.get("apply_verified") else 6)
    ]
    pending.sort(key=lambda job: (job.get("posted_at") or job.get("found_at", "")), reverse=True)
    verified_count = 0
    rate_limited_runs = 0
    queue = pending[:verify_max]
    index = 0
    while index < len(queue):
        job, err = verify_job(queue[index])
        if err == "429" and rate_limited_runs < 2:
            rate_limited_runs += 1
            time.sleep(120)
            continue
        if err == "429":
            errors.append("[verify] LinkedIn rate limit persists; rest of the queue retries next run")
            break
        if err:
            errors.append(f"[verify {queue[index]['id']}] {err}")
        elif queue[index].get("remote") is not None or queue[index].get("apply_verified"):
            verified_count += 1
        index += 1
        time.sleep(2.0)

    seen = set()
    errors = [e for e in errors if not (e in seen or seen.add(e))]

    jobs = sorted(
        store.values(),
        key=lambda job: (
            job.get("posted_at") or job.get("found_at", ""),
            job.get("found_at", ""),
        ),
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
        "keywords": active_keywords,
        "keywords_total": len(keywords),
        "location": location,
        "results_seen": counts,
        "new_jobs": total_new,
        "verified_this_run": verified_count,
        "remote_ok": remote_true,
        "remote_rejected": remote_false,
        "pruned_stale": len(stale_ids),
        "pruned_irrelevant": len(irrelevant_ids),
        "total_jobs_tracked": len(jobs),
        "errors": errors,
    }
    RUNS_FILE.write_text(
        json.dumps(runs[-49:] + [runs_payload], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print(
        f"Done. Tracked: {len(jobs)} | new: {total_new} | verified: {verified_count} "
        f"| remote: {remote_true} | rejected: {remote_false} | stale pruned: {len(stale_ids)} "
        f"| irrelevant pruned: {len(irrelevant_ids)} | errors: {len(errors)}"
    )
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
