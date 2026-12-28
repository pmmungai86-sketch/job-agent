# Job Agent Dashboard

A credential-free job-watching agent. An half-half-hourly GitHub Actions run searches
LinkedIn's **public guest job search** (no login, no password, no API keys) for
your keywords in your target geography, plus optional keyless remote-job boards.
It dedupes what it has already seen, tags each job as **Easy Apply** or
**External site**, and writes the results to `data/jobs.json`. You open the
dashboard, click, and apply.

## What gets checked

- Keywords and location come from `config.json` (edit freely). With many keywords,
  `keywords_per_run` searches a rotating batch each run (every 30 minutes) so every
  keyword is covered within a few hours without tripping LinkedIn's rate limits.
- Two regions are searched with the same keywords (see `regions` in `config.json`):
  USA (`geo_id` 103644278) and Europe (European Union, by location text — the EU
  geoId returns empty results inside the 24h window). Use the Region dropdown on
  the dashboard to see them separately.
- Every keyword search mirrors the LinkedIn UI filters: keyword + region geo +
  posted in the past 24 hours
  (`posted_within_hours: 24` → LinkedIn's `f_TPR=r86400`) + an Easy-Apply-only
  pass (`f_AL=true`) per keyword for tagging.
- The dashboard defaults to the **Easy Apply only** view; switch to "New jobs" or
  "All jobs" to see external-site postings too.
- Relevance: a job is kept only if its title matches the configured keywords or
  the reference role-title list in `agent/role_titles.json`; titles containing
  words like engineer/developer/software/scientist are always rejected.
- Easy Apply detection: each run also runs the search with LinkedIn's
  Easy-Apply-only filter (`f_AL=true`) per active keyword. Job pages show a plain
  "Apply" button for both Easy Apply and external jobs, so the search filter is
  the only reliable signal.
- Remote detection: LinkedIn's guest job pages no longer serve JSON-LD, so the
  agent classifies remote from the card's location text (remote postings say
  "Remote" or the bare country; office-bound ones show "City, ST"), plus a
  description scan for strong remote phrases during page verification. Jobs that
  expose neither stay "remote check pending".

## Greenhouse company boards (optional)

The agent also checks the public job boards of companies that use the
[Greenhouse](https://www.greenhouse.com/) ATS (list in `agent/company_boards.json`).
Greenhouse exposes a free JSON API per company — no login, no key, no throttling
problems. Jobs are kept only if: posted within `posted_within_hours`, the title
matches the role keywords (same `title_matches` filter as LinkedIn), and the
location/title signals remote. Results land in `data/greenhouse.json` and the
"🏢 Greenhouse jobs" dashboard tab.

The board list grows itself: `agent/discover_boards.py` runs once per day,
takes company names from free keyless sources (Remotive's public API + our own
LinkedIn results), guesses each company's Greenhouse board token and validates
it with one cheap request, then adds live boards (cap 2000, max 300 new per
day). Boards that produced a matching job recently are checked every run;
the full list is scanned once per day (`data/board_scan.json`). Curated boards
always stay checked every run. To pin a company manually, add
`{"token": "<slug>", "name": "<Name>", "curated": true}` to `company_boards.json`.

## Gmail job-email checking (optional)

The workflow also runs `agent/check_email.py`, which reads your Gmail over IMAP
and collects **job-related** emails (offers, interview invites, application
responses, rejections, job suggestions) into `data/emails.json`, shown in the
dashboard's **Job emails** tab.

Setup (never use your real password — Google blocks it anyway):

1. Turn on 2-Step Verification: <https://myaccount.google.com/security>
2. Create an App Password: <https://myaccount.google.com/apppasswords>
3. Add two GitHub Secrets: <https://github.com/pmmungai86-sketch/job-agent/settings/secrets/actions/new>
   - `GMAIL_ADDRESS` = your Gmail address
   - `GMAIL_APP_PASSWORD` = the 16-character app password

Without these secrets the step skips silently. Note: this repository is public,
so `data/emails.json` (subjects, sender names, short snippets) is publicly
readable. Only minimal metadata is stored; delete the secrets to stop collecting.

## Running it

### Hourly, automatically (recommended)

1. Push this folder to a GitHub repository.
2. The workflow `.github/workflows/hourly-jobs.yml` runs every 30 minutes and
   commits fresh data. (GitHub disables scheduled workflows on repos
   with no activity for 60 days — any manual interaction re-enables them.)
3. Optionally enable **Settings → Pages → Deploy from branch (main, /root)** to
   serve `index.html` as your live dashboard at `https://<user>.github.io/<repo>/`.

### Locally

```bash
pip install -r requirements.txt
python agent/fetch_jobs.py
python -m http.server 8080
# open http://localhost:8080
```

## Files

| Path | Purpose |
| --- | --- |
| `config.json` | Keywords, location, freshness window, source toggles |
| `agent/fetch_jobs.py` | The fetcher / deduper / tagger |
| `index.html` | The dashboard (plain HTML/JS, no build step) |
| `data/jobs.json` | Every job seen, deduped by id |
| `data/runs.json` | History of agent runs (last 50) |

## Notes on LinkedIn guest access

No credentials are used or stored. The public guest search endpoint is
unofficial: if LinkedIn rate-limits or changes it, the agent records the error
in `data/runs.json` and keeps your existing data — it never overwrites good
data with empty results. Sources can be toggled in `config.json`.
