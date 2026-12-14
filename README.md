# Job Agent Dashboard

A credential-free job-watching agent. An half-half-hourly GitHub Actions run searches
LinkedIn's **public guest job search** (no login, no password, no API keys) for
your keywords in your target geography, plus optional keyless remote-job boards.
It dedupes what it has already seen, tags each job as **Easy Apply** or
**External site**, and writes the results to `data/jobs.json`. You open the
dashboard, click, and apply.

## What gets checked

- Keywords and location come from `config.json` (edit freely). With many keywords,
  `keywords_per_run` searches a rotating batch each run so every keyword is covered
  within a few hours without tripping LinkedIn's rate limits.
- `posted_within_hours` controls how fresh jobs must be (default: last 24h).
- Easy Apply detection: the agent runs the same search twice — once filtered to
  Easy Apply postings, once unfiltered — and tags the overlap.

## Running it

### Hourly, automatically (recommended)

1. Push this folder to a GitHub repository.
2. The workflow `.github/workflows/half-half-hourly-jobs.yml` runs at the top of every
   hour and commits fresh data. (GitHub disables scheduled workflows on repos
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
