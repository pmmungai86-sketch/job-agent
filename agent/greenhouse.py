#!/usr/bin/env python3
"""Greenhouse company-board checker.

Greenhouse (greenhouse.com) is an ATS used by thousands of companies. Every
company board exposes a free public JSON API -- no login, no API key:

    https://boards-api.greenhouse.io/v1/boards/<token>/jobs

There is no master directory of all Greenhouse companies, so we keep a curated
list of boards in agent/company_boards.json (tech / e-commerce firms likely to
hire performance-marketing roles). Each run:

1. fetches every board (fast, friendly API),
2. keeps jobs published within config "posted_within_hours" (24h),
3. keeps only titles relevant to the role keywords (reuses fetch_jobs
   title_matches, the same filter as LinkedIn jobs),
4. keeps only jobs whose location/title signals remote (agent is remote-only),
5. tags regions (usa/europe) from the location text,
6. writes data/greenhouse.json for the dashboard "Greenhouse jobs" tab.

On any error the previous data file is left untouched and the script exits 0
so a Greenhouse hiccup never breaks the main job run.
"""

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from fetch_jobs import (  # noqa: E402
    CONFIG,
    title_matches,
    STRONG_REMOTE_PHRASES,
)

BOARDS_FILE = Path(__file__).resolve().parent / "company_boards.json"
OUT_FILE = ROOT / "data" / "greenhouse.json"
API_URL = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json",
}

US_MARKERS = (
    "united states", "usa", "u.s.", " remote", "remote-", "-remote", "remote,",
    "anywhere", "new york", "san francisco", "chicago", "austin", "seattle",
    "boston", "denver", "los angeles", "atlanta", "miami", "dallas", "denver",
    "washington, dc", "washington dc", "philadelphia", "phoenix", "houston",
)
EU_MARKERS = (
    "europe", "european union", "united kingdom", "england", "london", "uk",
    "ireland", "dublin", "germany", "berlin", "munich", "france", "paris",
    "netherlands", "amsterdam", "spain", "madrid", "barcelona", "italy",
    "portugal", "lisbon", "sweden", "stockholm", "denmark", "copenhagen",
    "poland", "warsaw", "czech", "prague", "romania", "bucharest", "austria",
    "vienna", "switzerland", "zurich", "belgium", "brussels", "finland",
    "helsinki", "norway", "oslo", "emea",
)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def age_hours(dt):
    if not dt:
        return None
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


def load_boards():
    try:
        boards = json.loads(BOARDS_FILE.read_text(encoding="utf-8"))
        return [b for b in boards if isinstance(b, dict) and b.get("token")]
    except Exception as e:
        print(f"Could not load company_boards.json: {e}")
        return []


def fetch_board(board):
    token = board["token"]
    try:
        r = requests.get(API_URL.format(token=token), headers=HEADERS, timeout=20)
    except requests.RequestException as e:
        print(f"  {board.get('name', token)}: request failed ({e.__class__.__name__})")
        return []
    if r.status_code != 200:
        print(f"  {board.get('name', token)}: HTTP {r.status_code}")
        return []
    try:
        jobs = r.json().get("jobs", [])
    except ValueError:
        print(f"  {board.get('name', token)}: bad JSON")
        return []
    out = []
    for job in jobs:
        url = job.get("absolute_url") or ""
        gh_jid = None
        try:
            gh_jid = parse_qs(urlparse(url).query).get("gh_jid", [None])[0]
        except Exception:
            pass
        out.append(
            {
                "id": gh_jid or url,
                "title": (job.get("title") or "").strip(),
                "company": board.get("name") or token,
                "location": (job.get("location") or {}).get("name", ""),
                "url": url,
                "first_published": job.get("first_published"),
                "updated_at": job.get("updated_at"),
            }
        )
    return out


def text_remote_signals(text):
    low = text.lower()
    if "remote" in low or "anywhere" in low or "work from home" in low:
        # reject false positives like "not remote" is rare; accept the signal
        return True
    return False


def is_remote(job):
    if text_remote_signals(job["location"]):
        return True
    if text_remote_signals(job["title"]):
        return True
    return False


def job_regions(job):
    text = f"{job['location']} {job['title']}".lower()
    regions = []
    if any(m in text for m in US_MARKERS) or "united states" in text:
        regions.append("usa")
    if any(m in text for m in EU_MARKERS):
        regions.append("europe")
    if not regions and ("anywhere" in text or "remote" in text):
        regions = ["usa", "europe"]  # global remote
    if not regions:
        regions = ["usa"]  # default, dashboard region filter still applies
    return regions


def main():
    boards = load_boards()
    if not boards:
        print("No Greenhouse boards configured; nothing to do.")
        return 0

    hours = float(CONFIG.get("posted_within_hours", 24))
    keywords = CONFIG.get("keywords", [])
    print(f"Checking {len(boards)} Greenhouse boards for jobs "
          f"posted in the last {hours:g}h ...")

    candidates = []
    for board in boards:
        found = fetch_board(board)
        if found:
            print(f"  {board.get('name', board['token'])}: {len(found)} jobs on board")
        candidates.extend(found)
        time.sleep(0.5)  # be polite to the free API

    kept, stale, irrelevant, not_remote = 0, 0, 0, 0
    seen = set()
    records = []
    for job in candidates:
        published = parse_iso(job.get("first_published"))
        age = age_hours(published)
        if age is None or age > hours:
            stale += 1
            continue
        if not title_matches(job["title"], keywords):
            irrelevant += 1
            continue
        if not is_remote(job):
            not_remote += 1
            continue
        key = (job["title"].lower(), job["company"].lower(), job["id"])
        if key in seen:
            continue
        seen.add(key)
        records.append(
            {
                "id": job["id"],
                "title": job["title"],
                "company": job["company"],
                "location": job["location"],
                "url": job["url"],
                "posted_at": job["first_published"],
                "remote": True,
                "regions": job_regions(job),
                "found_at": now_iso(),
            }
        )
        kept += 1

    records.sort(key=lambda r: (r["posted_at"] or "", r["found_at"]), reverse=True)

    if not records and candidates:
        # every board answered but nothing matched -- still write the empty
        # result so the dashboard reflects reality
        pass
    if candidates or records:
        OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
        OUT_FILE.write_text(
            json.dumps(records, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    else:
        print("All board requests failed; keeping previous data/greenhouse.json.")

    print(
        f"Greenhouse: kept {kept} jobs "
        f"(skipped: {stale} older than {hours:g}h, {irrelevant} not matching "
        f"role titles, {not_remote} not remote)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
