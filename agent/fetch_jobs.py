#!/usr/bin/env python3
"""Credential-free job checker.

Pulls recent jobs from LinkedIn's public guest search (no login) and keyless
remote-job boards, using the filters behind the user's LinkedIn UI search:
keyword + exact US geo + posted in the past 24h + an Easy-Apply-only pass
per keyword for tagging.

Remote detection (LinkedIn's guest job pages stopped serving JSON-LD, so the
page alone is no longer a reliable source):
  1. Card location text — remote postings say "Remote" or the bare country
     ("United States"); postings tied to an office show "City, ST". This
     classifies most jobs with no extra requests.
  2. Page verification (newest first) — JobPosting JSON-LD when present,
     otherwise strong remote phrases in the description text.
Jobs that expose neither stay "remote check pending" on the dashboard.

Results are deduped by title+company and written to data/ for the dashboard.
"""

import json
import random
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

ROLE_TITLES = []
_role_titles_file = Path(__file__).resolve().parent / "role_titles.json"
if _role_titles_file.exists():
    try:
        _loaded = json.loads(_role_titles_file.read_text(encoding="utf-8"))
        if isinstance(_loaded, list):
            ROLE_TITLES = [t for t in _loaded if isinstance(t, str) and t.strip()]
    except ValueError:
        ROLE_TITLES = []

GENERIC_WORDS = {"senior", "sr", "jr", "ii", "iii", "head", "of", "and", "the", "team"}

# Titles containing these are never marketing roles (guards against e.g.
# "Marketing Technology Senior Engineer" matching via the word "marketing").
REJECT_WORDS = {"engineer", "engineering", "developer", "software", "scientist"}

STRONG_REMOTE_PHRASES = (
    "100% remote",
    "fully remote",
    "work from anywhere",
    "remote-first",
    "remote first",
    "work remotely",
    "remote position",
    "remote role",
    "100% work from home",
)

COMPANY_TYPES = {"agencies": [], "agency_patterns": []}
_company_types_file = Path(__file__).resolve().parent / "company_types.json"
if _company_types_file.exists():
    try:
        _loaded = json.loads(_company_types_file.read_text(encoding="utf-8"))
        if isinstance(_loaded, dict):
            COMPANY_TYPES.update(
                agencies=[a.lower() for a in _loaded.get("agencies", []) if isinstance(a, str)],
                agency_patterns=[p.lower() for p in _loaded.get("agency_patterns", []) if isinstance(p, str)],
            )
    except ValueError:
        pass


def classify_company(name):
    """Return 'agency' for known recruiters/staffing firms, else 'direct'.

    Uses a curated list plus strong name patterns only ("staffing",
    "recruiting", ...). Weak words like "group" or "partners" are
    deliberately avoided — they mislabel direct employers.
    """
    text = f" {re.sub(r'[^a-z0-9&.\- ]+', ' ', (name or '').lower())} "
    for agency in COMPANY_TYPES["agencies"]:
        if re.search(rf"(?<![a-z0-9-]){re.escape(agency)}(?![a-z0-9-])", text):
            return "agency"
    for pattern in COMPANY_TYPES["agency_patterns"]:
        if re.search(rf"(?<![a-z0-9-]){re.escape(pattern)}(?![a-z0-9-])", text):
            return "agency"
    return "direct"


def _tokens(text):
    return {
        word
        for word in re.findall(r"[a-z0-9]+", text.lower())
        if word not in GENERIC_WORDS and len(word) > 1
    }


def title_matches(title, keywords):
    """True when every significant token of any reference title/keyword
    appears in the job title. References are the configured keywords plus
    the full role-title list in agent/role_titles.json. Titles containing a
    REJECT_WORDS token are always irrelevant."""
    title_tokens = _tokens(title or "")
    if not title_tokens:
        return False
    if title_tokens & REJECT_WORDS:
        return False
    for ref in list(keywords) + ROLE_TITLES:
        ref_tokens = _tokens(ref)
        if ref_tokens and ref_tokens <= title_tokens:
            return True
    return False


def remote_from_location(location):
    """Classify remote from the search card's location text.

    Returns True (remote), False (tied to an office/city), or None when the
    text alone is ambiguous (e.g. bare "United States").
    """
    loc = (location or "").strip().lower()
    if not loc:
        return None
    if "remote" in loc:
        return True
    if "," in loc:
        return False
    return None


def remote_from_page_text(soup):
    """Fallback remote signal from strong phrases in the page text.

    Only upgrades to True — weak mentions never reject a job. Returns None
    when nothing conclusive is found.
    """
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).lower()
    if not text:
        return None
    if any(phrase in text for phrase in STRONG_REMOTE_PHRASES):
        return True
    return None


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
    ref = parse_iso(job.get("posted_at") or job.get("found_at") or "")
    if not ref:
        return 0.0
    dt = datetime.fromisoformat(ref.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


def is_stale(job, window_hours):
    if not job.get("posted_at"):
        return False
    tolerance = 24 if job.get("posted_date_only") else 0
    return age_hours(job) > window_hours + tolerance


def fetch_linkedin_search(keyword, location, hours, easy_only, start=0, geo_id=None):
    params = {
        "keywords": keyword,
        "location": location,
        "f_TPR": f"r{hours * 3600}",
        "start": start,
    }
    gid = str(geo_id if geo_id is not None else CONFIG.get("geo_id", "")).strip()
    if gid:
        params["geoId"] = gid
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


def parse_linkedin_cards(html, keyword, easy_apply, region="usa"):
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
                "region": [region],
                "found_at": now_iso(),
            }
        )
    return jobs


def extract_job_details(soup):
    """Return (remote, apply_url, date_posted).

    Each value may be None/'' if the page does not determine it. Remote comes
    from the JobPosting JSON-LD (jobLocationType == TELECOMMUTE). The apply
    button is NOT used to decide Easy Apply: guest pages render a plain
    'Apply' button for both Easy Apply and external jobs, so apply type is
    determined by the f_AL=true search filter instead. The button only
    yields the external apply URL when one is present.
    """
    remote = None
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
        href = (btn.get("href") or "").strip()
        if href.startswith("http"):
            domain = href.split("/")[2] if len(href.split("/")) > 2 else ""
            if domain and "linkedin.com" not in domain and not apply_url:
                apply_url = href

    return remote, apply_url, date_posted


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
    remote, apply_url, date_posted = extract_job_details(soup)
    if remote is None:
        remote = remote_from_page_text(soup)
    if remote is not None:
        job["remote"] = remote
        job["verified"] = True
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
    global_markers = ("anywhere", "remote worldwide", "global")
    jobs = []
    for item in payload.get("jobs", []):
        candidate_type = item.get("candidate_required_location", "") or ""
        lowered = candidate_type.lower()
        if not any(marker in lowered for marker in us_markers):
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
                "region": ["usa", "europe"] if any(m in lowered for m in global_markers) else ["usa"],
                "found_at": now_iso(),
            }
        )
    return jobs, None


def load_jobs():
    if JOBS_FILE.exists():
        try:
            jobs = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
            if isinstance(jobs, list):
                store = {
                    job["id"]: job
                    for job in jobs
                    if isinstance(job, dict) and job.get("id")
                }
                # migrate pre-region records: they all came from the USA search
                for job in store.values():
                    if not job.get("region"):
                        job["region"] = ["usa"]
                return store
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
    for region in candidate.get("region", []):
        if region not in current.setdefault("region", []):
            current["region"].append(region)
    if current.get("posted_date_only") and candidate.get("posted_at") and not candidate.get("posted_date_only"):
        current["posted_at"] = candidate["posted_at"]
        current["posted_date_only"] = False
    return "existing"


def dedupe_store(store):
    """Collapse jobs that share the same title and company into one record.

    LinkedIn often serves the same posting under multiple ids. The best
    record is kept (LinkedIn source first, then precise posted time, then
    most verification attempts) and everything known about the duplicates
    is merged into it.
    """
    groups = {}
    order = []
    for job_id, job in store.items():
        key = (
            (job.get("title") or "").strip().lower(),
            (job.get("company") or "").strip().lower(),
        )
        if not key[0] or not key[1]:
            key = ("__id__", job_id)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(job)

    def rank(job):
        return (
            1 if job.get("source") == "linkedin" else 0,
            0 if job.get("posted_date_only") else 1,
            job.get("verify_attempts", 0),
        )

    merged_store = {}
    removed = 0
    for key in order:
        group = groups[key]
        best = max(group, key=rank)
        for other in group:
            if other is best:
                continue
            removed += 1
            for keyword in other.get("keywords", []):
                if keyword not in best.setdefault("keywords", []):
                    best["keywords"].append(keyword)
            for region in other.get("region", []):
                if region not in best.setdefault("region", []):
                    best["region"].append(region)
            if other.get("easy_apply"):
                best["easy_apply"] = True
            if other.get("apply_verified"):
                best["apply_verified"] = True
            if other.get("remote") is True:
                best["remote"] = True
                best["verified"] = True
            elif other.get("remote") is False and best.get("remote") is None:
                best["remote"] = False
                best["verified"] = True
            if not best.get("apply_url") and other.get("apply_url"):
                best["apply_url"] = other["apply_url"]
            if best.get("posted_date_only") and other.get("posted_at") and not other.get("posted_date_only"):
                best["posted_at"] = other["posted_at"]
                best["posted_date_only"] = False
            best["verify_attempts"] = max(
                best.get("verify_attempts", 0), other.get("verify_attempts", 0)
            )
            found = min(
                best.get("found_at", ""), other.get("found_at", "")
            )
            if found:
                best["found_at"] = found
        merged_store[best["id"]] = best
    return merged_store, removed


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
    easy_ids_all = set()
    easy_regions_ok = set()
    easy_keywords_ok = {}  # region name -> set of keywords whose f_AL search succeeded

    regions = CONFIG.get("regions") or [
        {"name": "usa", "geo_id": CONFIG.get("geo_id", ""), "location": location}
    ]

    for region in regions:
        region_name = region.get("name", "usa")
        region_geo = region.get("geo_id", "")
        region_loc = region.get("location", location)
        easy_keywords_ok.setdefault(region_name, set())
        for keyword in active_keywords:
            keyword_seen = 0
            candidates = {}
            easy_ids_kw = set()
            easy_search_ok = False
            for page in range(max_pages):
                html, err = fetch_linkedin_search(
                    keyword, region_loc, hours, easy_only=False, start=page * 25,
                    geo_id=region_geo,
                )
                if err and "429" in err and page == 0:
                    time.sleep(120)
                    html, err = fetch_linkedin_search(
                        keyword, region_loc, hours, easy_only=False, start=0,
                        geo_id=region_geo,
                    )
                if err:
                    errors.append(f"[{region_name}/{keyword} p{page}] {err}")
                    break
                cards = parse_linkedin_cards(html, keyword, easy_apply=False, region=region_name)
                for card in cards:
                    if card["id"] not in candidates:
                        candidates[card["id"]] = card
                keyword_seen += len(cards)
                if len(cards) < 25:
                    break
                time.sleep(2.0)
            counts[f"{keyword}@{region_name}"] = keyword_seen

            html, err = fetch_linkedin_search(
                keyword, region_loc, hours, easy_only=True, start=0,
                geo_id=region_geo,
            )
            if err:
                errors.append(f"[{region_name}/{keyword} f_AL] {err}")
            else:
                easy_search_ok = True
                easy_regions_ok.add(region_name)
                easy_keywords_ok[region_name].add(keyword)
                for card in parse_linkedin_cards(html, keyword, easy_apply=True, region=region_name):
                    easy_ids_all.add(card["id"])
                    easy_ids_kw.add(card["id"])
                    if card["id"] not in candidates:
                        candidates[card["id"]] = card

            for candidate in candidates.values():
                if is_stale(candidate, hours):
                    continue
                if strict_title and not title_matches(candidate["title"], keywords):
                    continue
                if easy_search_ok:
                    candidate["easy_apply"] = candidate["id"] in easy_ids_kw
                    candidate["apply_verified"] = True
                if merge_candidate(store, candidate) == "new":
                    total_new += 1

            if region is regions[0] and CONFIG.get("include_remote_boards", False):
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

    store, dupes_removed = dedupe_store(store)

    loc_classified = 0
    for job in store.values():
        if job.get("source") != "linkedin" or job.get("remote") is not None:
            continue
        hay = f"{job.get('title', '')} {job.get('location', '')}".lower()
        if "remote" in hay:
            job["remote"] = True
            job["verified"] = True
            loc_classified += 1
            continue
        loc_remote = remote_from_location(job.get("location", ""))
        if loc_remote is not None:
            job["remote"] = loc_remote
            job["verified"] = True
            loc_classified += 1

    for job in store.values():
        if job.get("source") != "linkedin":
            continue
        # only re-tag jobs whose keyword+region combination had a successful
        # Easy-Apply (f_AL) search this run
        covered = any(
            region in easy_regions_ok
            and set(job.get("keywords", [])) & easy_keywords_ok.get(region, set())
            for region in job.get("region", ["usa"])
        )
        if not covered:
            continue
        if job["id"] in easy_ids_all:
            job["easy_apply"] = True
        else:
            job["easy_apply"] = False
        job["apply_verified"] = True

    for job in store.values():
        job["employer_type"] = classify_company(job.get("company", ""))

    pending = [
        job
        for job in store.values()
        if job["source"] == "linkedin"
        and job.get("verified") is False
        and job.get("verify_attempts", 0) < 6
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
            time.sleep(180)
            continue
        if err == "429":
            errors.append("[verify] LinkedIn rate limit persists; rest of the queue retries next run")
            break
        if err:
            errors.append(f"[verify {queue[index]['id']}] {err}")
        elif queue[index].get("remote") is not None:
            verified_count += 1
        index += 1
        time.sleep(random.uniform(8, 15))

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
        "dupes_removed": dupes_removed,
        "remote_classified_by_location": loc_classified,
        "regions": [r.get("name") for r in regions],
        "region_jobs": {
            r.get("name", "usa"): sum(
                1 for j in jobs if r.get("name", "usa") in j.get("region", ["usa"])
            )
            for r in regions
        },
        "agency_jobs": sum(1 for j in jobs if j.get("employer_type") == "agency"),
        "easy_apply_total": sum(1 for j in jobs if j.get("easy_apply")),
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
        f"| irrelevant pruned: {len(irrelevant_ids)} | dupes removed: {dupes_removed} "
        f"| easy apply: {runs_payload['easy_apply_total']} "
        f"| remote by location: {loc_classified} "
        f"| agency jobs: {runs_payload['agency_jobs']} "
        f"| per region: {runs_payload['region_jobs']} | errors: {len(errors)}"
    )
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
