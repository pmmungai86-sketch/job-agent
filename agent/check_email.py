#!/usr/bin/env python3
"""Gmail job-email checker (credential-free for the codebase: the account is
accessed with a Google App Password supplied via GitHub Secrets).

Reads recent mail over IMAP, keeps only job-related messages, categorises
them (offer / interview / response / rejection / application confirmation /
job suggestion) and writes data/emails.json for the dashboard's Emails tab.

Exits 0 with a friendly message when the secrets are not configured, so the
scheduled workflow never fails for users without Gmail enabled.
"""

import email
import imaplib
import json
import os
import re
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
EMAILS_FILE = DATA_DIR / "emails.json"
STATE_FILE = DATA_DIR / "email_state.json"

GMAIL_USER = os.environ.get("GMAIL_ADDRESS", "").strip()
GMAIL_PASS = os.environ.get("GMAIL_APP_PASSWORD", "").strip()

MAX_KEEP = 200
SNIPPET_LEN = 220

CATEGORIES = [
    ("offer", re.compile(r"offer|congratulat|we[' ]?d like to hire|welcome aboard", re.I)),
    ("interview", re.compile(r"interview|next steps|schedule a call|availability|meet with|invite you to", re.I)),
    ("rejection", re.compile(r"unfortunately|not moving forward|decided to (?:move forward with|pursue) other|regret to inform|won[' ]?t be moving|position has been filled", re.I)),
    ("response", re.compile(r"application (?:received|update|status)|thanks? for (?:applying|your application)|we received your application|your application to|assessment|screening", re.I)),
    ("suggestion", re.compile(r"jobs? you may be (?:interested in)|job alert|new jobs? (?:match|for) your|recommended jobs?", re.I)),
]

# Never shown, even if they look job-related: auto-responses and LinkedIn's
# own confirmations/teasers the user explicitly filtered out.
NOISE = re.compile(
    r"automatic reply|auto-reply|autoreply|out of office|"
    r"you applied to|application (?:was )?sent to|your application (?:was )?sent|"
    r"application (?:was )?viewed|viewed your application",
    re.I,
)

# A message is job-related if it matches any of these signals
RELEVANT = re.compile(
    r"job|offer|interview|applicat|position|role|hiring|recruit|candidate|"
    r"cv|resume|opportunity|assessment|screening|onboarding",
    re.I,
)
RELEVANT_SENDERS = re.compile(r"linkedin\.com|@(?:glassdoor|indeed|ziprecruiter|greenhouse|lever\.co|workday|smartrecruiters|myworkdayjobs)", re.I)


def categorize(subject, frm, body):
    if NOISE.search(subject or "") or NOISE.search(body[:300]):
        return None
    haystack = f"{subject} {body[:600]}"
    for name, rx in CATEGORIES:
        if rx.search(subject) or rx.search(body[:600]):
            return name
    if RELEVANT_SENDERS.search(frm) and RELEVANT.search(haystack):
        return "suggestion"
    if RELEVANT.search(subject):
        return "response"
    return None


def decode(raw):
    try:
        return str(make_header(decode_header(raw or "")))
    except Exception:
        return raw or ""


def body_text(msg):
    """Best-effort plain text from an email.message.Message."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                try:
                    payload = part.get_payload(decode=True) or b""
                    return payload.decode(part.get_content_charset() or "utf-8", "replace")
                except Exception:
                    continue
        return ""
    try:
        payload = msg.get_payload(decode=True) or b""
        charset = msg.get_content_charset() or "utf-8"
        text = payload.decode(charset, "replace")
    except Exception:
        text = str(msg.get_payload())
    return re.sub(r"<[^>]+>", " ", text)


def load(path, default):
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, type(default)):
                return data
        except ValueError:
            pass
    return default


def snippet(text):
    text = re.sub(r"\s+", " ", text).strip()
    return text[:SNIPPET_LEN] + ("…" if len(text) > SNIPPET_LEN else "")


def main():
    if not GMAIL_USER or not GMAIL_PASS:
        print("Gmail not configured: set GMAIL_ADDRESS and GMAIL_APP_PASSWORD "
              "in GitHub Secrets to enable the Emails tab.")
        return 0

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    emails = load(EMAILS_FILE, [])
    # also drop previously collected emails that are now on the noise list
    emails = [e for e in emails if not NOISE.search(e.get("subject", ""))]
    state = load(STATE_FILE, {})
    seen_ids = {e.get("message_id") for e in emails}
    last_uid = int(state.get("last_uid", 0))
    since = state.get("since_date", "")

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=60)
        mail.login(GMAIL_USER, GMAIL_PASS)
        mail.select("INBOX", readonly=True)
    except imaplib.IMAP4.error as exc:
        # wrong app password / IMAP disabled / rate limited
        msg = str(exc)
        if "AUTHENTICATE" in msg.upper() or "Invalid" in msg or "failed" in msg.lower():
            print("Gmail login failed — check GMAIL_ADDRESS / GMAIL_APP_PASSWORD "
                  "in GitHub Secrets (they must be an App Password, not your "
                  "normal password). Nothing was changed.", file=sys.stderr)
            return 0
        raise

    # IMAP search syntax is strict (no chained ORs), so fetch everything since
    # the checkpoint and filter relevance locally with categorize().
    if not since:
        since = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%d-%b-%Y")
    try:
        status, data = mail.uid("SEARCH", None, f'SINCE "{since}"')
    except imaplib.IMAP4.error as exc:
        print(f"Gmail search failed: {exc}", file=sys.stderr)
        mail.logout()
        return 0
    if status != "OK":
        print("Gmail search failed", file=sys.stderr)
        mail.logout()
        return 0

    uids = [int(u) for u in (data[0] or b"").split()]
    new_uids = [u for u in uids if u > last_uid]
    added = 0
    max_uid = last_uid

    for uid in reversed(new_uids[-100:]):  # newest first, cap per run
        status, msg_data = mail.uid("FETCH", str(uid).encode(), "(RFC822)")
        if status != "OK" or not msg_data or msg_data[0] is None:
            continue
        msg = email.message_from_bytes(msg_data[0][1])
        # machine-generated auto-responses (vacation replies etc.)
        auto_submitted = (msg.get("Auto-Submitted") or "").strip().lower()
        if auto_submitted and auto_submitted != "no":
            max_uid = max(max_uid, uid)
            continue
        subject = decode(msg.get("Subject", ""))
        frm = decode(msg.get("From", ""))
        date = msg.get("Date", "")
        try:
            date_iso = parsedate_to_datetime(date).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            date_iso = ""
        text = body_text(msg)
        category = categorize(subject, frm, text)
        max_uid = max(max_uid, uid)
        if not category:
            continue
        message_id = (msg.get("Message-ID") or "").strip()
        if message_id in seen_ids:
            continue
        gmail_link = (
            "https://mail.google.com/mail/u/0/#search/rfc822msgid%3A"
            + urllib.parse.quote(message_id, safe="")
            if message_id else ""
        )
        emails.append(
            {
                "message_id": message_id,
                "uid": uid,
                "category": category,
                "from_name": re.sub(r"\s*<[^>]*>\s*", "", frm).strip()[:80] or frm[:80],
                "subject": subject[:160],
                "snippet": snippet(text),
                "date": date_iso,
                "gmail_link": gmail_link,
                "found_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
        added += 1

    mail.logout()

    # newest first, cap storage
    emails.sort(key=lambda e: e.get("date") or e.get("found_at", ""), reverse=True)
    EMAILS_FILE.write_text(json.dumps(emails[:MAX_KEEP], indent=2, ensure_ascii=False), encoding="utf-8")

    # checkpoint: today's date (IMAP SINCE is date-only) + highest uid seen
    state = {
        "last_uid": max_uid,
        "since_date": (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%d-%b-%Y"),
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")

    counts = {}
    for e in emails:
        counts[e["category"]] = counts.get(e["category"], 0) + 1
    print(f"Email check done. new job-related: {added} | tracked: {len(emails)} | by category: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
