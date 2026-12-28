#!/usr/bin/env python3
"""Greenhouse company-board checker.

Greenhouse (greenhouse.com) is an ATS used by thousands of companies. Every
company board exposes a free public JSON API -- no login, no API key:

    https://boards-api.greenhouse.io/v1/boards/<token>/jobs

There is no master directory of all Greenhouse companies, so the board list in
agent/company_boards.json is grown automatically by agent/discover_boards.py
(plus a curated seed list). Each run:

1. picks which boards to check (two-tier, to stay fast as the list grows):
   - priority boards: the curated seed + boards that produced a matching job
     in the last 14 days (tracked in data/board_meta.json) -> every run,
   - all remaining boards too -> once per day (tracked in
     data/board_scan.json); with up to 2000 boards this full scan is the
     slow part of the day and is paced politely,
2. keeps jobs published within config "posted_within_hours" (24h),
3. keeps only titles relevant to the role keywords (reuses fetch_jobs
   title_matches, the same filter as LinkedIn jobs),
4. keeps only jobs whose location/title signals remote (agent is remote-only),
5. tags regions (usa/europe) from the location text,
6. merges the results into data/greenhouse.json (pruning records older than
   the freshness window) for the dashboard "Greenhouse jobs" tab.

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
)

BOARDS_FILE = Path(__file__).resolve().parent / "company_boards.json"
OUT_FILE = ROOT / "data" / "greenhouse.json"
META_FILE = ROOT / "data" / "board_meta.json"
SCAN_FILE = ROOT / "data" / "board_scan.json"
API_URL = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json",
}

SCAN_SLEEP = 0.25          # pacing between board requests
PRIORITY_DAYS = 14         # boards with a hit in this window are priority
US_MARKERS = (
    "united states", "usa", "u.s.", " remote", "remote-", "-remote", "remote,",
    "anywhere", "new york", "san francisco", "chicago", "austin", "seattle",
    "boston", "denver", "los angeles", "atlanta", "miami", "dallas",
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


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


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


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_boards():
    boards = load_json(BOARDS_FILE, [])
    return [b for b in boards if isinstance(b, dict) and b.get("token")]


def fetch_board(board):
    token = board["token"]
    try:
        r = requests.get(API_URL.format(token=token), headers=HEADERS, timeout=20)
    except requests.RequestException as e:
        print(f"  {board.get('name', token)}: request failed ({e.__class__.__name__})")
        return []
    if r.status_code == 404:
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
    return "remote" in low or "anywhere" in low or "work from home" in low


def is_remote(job):
    return text_remote_signals(job["location"]) or text_remote_signals(job["title"])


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


def relevant_records(raw_jobs, hours, keywords):
    """Filter raw board jobs down to relevant/remote/fresh records."""
    records = []
    for job in raw_jobs:
        published = parse_iso(job.get("first_published"))
        age = age_hours(published)
        if age is None or age > hours:
            continue
        if not title_matches(job["title"], keywords):
            continue
        if not is_remote(job):
            continue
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
    return records


def main():
    boards = load_boards()
    if not boards:
        print("No Greenhouse boards configured; nothing to do.")
        return 0

    hours = float(CONFIG.get("posted_within_hours", 24))
    keywords = CONFIG.get("keywords", [])
    meta = load_json(META_FILE, {})          # token -> last_relevant iso
    scan = load_json(SCAN_FILE, {})          # {"last_full_scan": date}
    full_scan_due = scan.get("last_full_scan") != today()

    priority_cutoff = time.time() - PRIORITY_DAYS * 24 * 3600
    priority, rest = [], []
    for b in boards:
        token = b["token"]
        if b.get("curated"):
            priority.append(b)
            continue
        last_rel = meta.get(token)
        ts = parse_iso(last_rel).timestamp() if last_rel else 0
        (priority if ts >= priority_cutoff else rest).append(b)

    to_check = list(boards) if full_scan_due else priority
    print(
        f"Checking {len(to_check)}/{len(boards)} Greenhouse boards "
        f"(full scan {'due' if full_scan_due else 'already ran today'}) ..."
    )

    all_records = []
    checked_tokens = set()
    for board in to_check:
        raw = fetch_board(board)
        checked_tokens.add(board["token"])
        recs = relevant_records(raw, hours, keywords)
        if recs:
            print(f"  {board.get('name', board['token'])}: {len(recs)} matching jobs")
            all_records.extend(recs)
            meta[board["token"]] = now_iso()
        if full_scan_due:
            time.sleep(SCAN_SLEEP)

    # merge with previously stored records, prune anything older than the window
    existing = load_json(OUT_FILE, [])
    seen = set()
    merged = []
    for rec in all_records + existing:
        key = (rec["title"].lower(), rec["company"].lower(), rec["id"])
        if key in seen:
            continue
        seen.add(key)
        published = parse_iso(rec.get("posted_at"))
        age = age_hours(published)
        if age is not None and age <= hours:
            merged.append(rec)
    merged.sort(key=lambda r: (r["posted_at"] or "", r["found_at"]), reverse=True)

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(
        json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    META_FILE.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if full_scan_due:
        SCAN_FILE.write_text(
            json.dumps({"last_full_scan": today(), "boards": len(to_check)}, indent=2)
            + "\n",
            encoding="utf-8",
        )

    print(
        f"Greenhouse: {len(merged)} jobs in the tab "
        f"({len(all_records)} fresh this run from {len(checked_tokens)} boards; "
        f"full scan {'done' if full_scan_due else 'skipped'})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
