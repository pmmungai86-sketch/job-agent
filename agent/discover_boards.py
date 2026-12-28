#!/usr/bin/env python3
"""Greenhouse board discovery.

Greenhouse has no master directory of its customers, so we grow the board list
ourselves. Every day this script:

1. collects candidate company names from keyless free sources:
   - Remotive's public remote-jobs API (thousands of hiring companies),
   - companies already seen in our own data/jobs.json (from LinkedIn),
2. turns each name into the usual Greenhouse board-token guesses
   ("Triple Whale" -> "triplewhale", "triple-whale"),
3. validates each guess with one cheap unauthenticated request to
   boards-api.greenhouse.io (200 = live board, 404 = no board),
4. appends newly found live boards to agent/company_boards.json (curated
   boards always stay first), up to a hard cap so scans stay fast,
5. records the last-run date in data/discovery_state.json and exits early
   when it already ran today (the workflow calls it every 30 minutes).

Exits 0 on any problem so a discovery hiccup never breaks the job run.
"""

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
BOARDS_FILE = ROOT / "agent" / "company_boards.json"
STATE_FILE = ROOT / "data" / "discovery_state.json"
JOBS_FILE = ROOT / "data" / "jobs.json"

REMOTIVE_URL = "https://remotive.com/api/remote-jobs?limit=100&page={page}"
REMOTIVE_PAGES = 8          # ~800 jobs per run -> company names
MAX_BOARDS = 2000           # hard cap so daily full scans stay fast
MAX_NEW_PER_DAY = 300       # keep each discovery run under ~10 minutes
VALIDATE_SLEEP = 0.15       # polite pacing for the free API

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json",
}


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def slug_candidates(name):
    """Usual Greenhouse token shapes: 'acme corp' -> 'acmecorp', 'acme-corp'."""
    low = name.lower().strip()
    low = re.sub(r"[’'`.]", "", low)
    words = re.findall(r"[a-z0-9]+", low)
    if not words or len(words) > 5:
        return []
    return ["".join(words), "-".join(words)]


def collect_company_names():
    names = []
    # 1. Companies already in our LinkedIn/remotive job store
    for job in load_json(JOBS_FILE, []):
        c = (job.get("company") or "").strip()
        if c:
            names.append(c)
    # 2. Remotive public API (no key needed)
    for page in range(1, REMOTIVE_PAGES + 1):
        try:
            r = requests.get(REMOTIVE_URL.format(page=page), headers=HEADERS, timeout=20)
            if r.status_code != 200:
                break
            for job in r.json().get("jobs", []):
                c = (job.get("company_name") or "").strip()
                if c:
                    names.append(c)
        except requests.RequestException:
            break
    # dedupe, keep order
    seen, out = set(), []
    for n in names:
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def validate_token(token):
    try:
        r = requests.get(
            f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
            headers=HEADERS,
            timeout=15,
        )
        if r.status_code == 200:
            try:
                return len(r.json().get("jobs", []))
            except ValueError:
                return None
    except requests.RequestException:
        return None
    return None


def main():
    state = load_json(STATE_FILE, {})
    if state.get("last_run") == today():
        print(f"Board discovery already ran today ({today()}); skipping.")
        return 0

    boards = load_json(BOARDS_FILE, [])
    if not isinstance(boards, list):
        boards = []
    curated = [b for b in boards if b.get("curated")]
    discovered = [b for b in boards if not b.get("curated")]
    known_tokens = {b["token"] for b in boards if b.get("token")}

    print(f"Discovery: {len(curated)} curated + {len(discovered)} discovered boards so far.")

    names = collect_company_names()
    print(f"Discovery: {len(names)} unique candidate company names.")

    added = 0
    checked = 0
    for name in names:
        if added >= MAX_NEW_PER_DAY:
            break
        if len(curated) + len(discovered) >= MAX_BOARDS:
            print(f"Discovery: board cap ({MAX_BOARDS}) reached.")
            break
        for token in slug_candidates(name):
            if token in known_tokens:
                continue
            checked += 1
            count = validate_token(token)
            if count is not None:
                known_tokens.add(token)
                discovered.append({"token": token, "name": name})
                added += 1
                print(f"  + {name} -> '{token}' ({count} jobs)")
                break
            time.sleep(VALIDATE_SLEEP)

    # curated boards first, then discovered ones
    merged = curated + discovered
    BOARDS_FILE.write_text(
        json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    STATE_FILE.write_text(
        json.dumps({"last_run": today(), "checked": checked, "added": added}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    print(f"Discovery: validated {checked} candidate tokens, added {added} new boards. "
          f"Total boards: {len(merged)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
