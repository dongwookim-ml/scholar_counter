# Scholar Citation Tracker

Tracks the citation counts on a Google Scholar profile over time and publishes
a dashboard of the history: totals, per-paper trends, and change between
snapshots.

**Dashboard: <https://dongwookim-ml.github.io/scholar_counter/>**

A GitHub Actions workflow scrapes the profile once a day, commits the snapshot
to this repository, and redeploys the dashboard. No machine of yours needs to
be running.

> **Google now refuses GitHub's runners.** Since 2026-10-30 every direct scrape
> from Actions has been answered with `403`. Daily updates need a free
> [SerpApi](https://serpapi.com) key stored as the repository secret
> `SERPAPI_API_KEY`; see [SerpApi fallback](#serpapi-fallback).

## How it works

```
GitHub Actions (daily)
  └─ scrape profile ─→ data/snapshots/YYYYMMDDTHHMMSS.json ─→ commit
                                   │
                                   └─→ build static site ─→ GitHub Pages
```

`data/snapshots/` is the source of truth: one small JSON file per scrape,
committed to the repo so the history survives the ephemeral runner. Keys are
sorted, so a day's diff shows exactly which papers moved.

`scholar.db` is a **derived cache**, rebuilt from those JSON files whenever the
two disagree. It is never committed. Aggregation runs in SQL, which is why the
dashboard stays fast as the history grows.

## Local use

```bash
pip install -e ".[dev]"
scholar-counter serve
```

Then open <http://127.0.0.1:8080>. On a fresh clone the cache is built
automatically from the committed JSON.

| Command | Purpose |
| --- | --- |
| `scholar-counter serve` | Run the dashboard locally (default command) |
| `scholar-counter build` | Generate the static site into `site/` |
| `scholar-counter update` | Scrape once and record a snapshot |
| `scholar-counter update --skip-if-fresh-hours H` | Scrape only if the newest snapshot is older than H |
| `scholar-counter status` | Print what is currently stored |
| `scholar-counter check` | Exit non-zero if the data has gone stale |
| `scholar-counter sync` | Force-rebuild the cache from JSON |
| `scholar-counter export` | Write the cache back out as JSON |

Every command also works as `python -m scholar_counter.cli <command>`.

Local scraping is **off by default** — GitHub owns the daily crawl, and a
second scheduler would write competing snapshots. Set `SCHOLAR_AUTO_UPDATE=1`
if you want a local instance to scrape as well.

## The daily workflow

Google Scholar refuses many datacenter IPs outright, answering `403` rather
than serving the profile. This is a property of the runner's egress IP, not of
the request, so retrying inside a single job is close to useless: every attempt
shares that same IP.

`.github/workflows/daily-update.yml` works around it by running **every four
hours** instead of once. Each run lands on a different runner, and the first
one Google is willing to serve records the day's snapshot. Runs that find a
snapshot less than 20 hours old exit immediately without scraping, so the extra
schedule costs seconds, not six scrapes a day.

A refused run logs a warning and finishes green, because the next attempt is
four hours away and a red run per block would be noise. The alarm is staleness
instead: a scheduled run fails if the newest snapshot is more than 48 hours
old, which means the blocking has stopped being transient. That check runs
after the deploy, so a stale-data alarm never blocks publishing.

Snapshots are committed only when the data changed, and a failed scrape writes
nothing, so the history never gains a bogus point. Pushes touching
`scholar_counter/**` redeploy the site without scraping.

### SerpApi fallback

Rotating runners stopped being enough on 2026-10-30: from then on Google
refused every one of them, run after run, for weeks. When a direct scrape fails
and a SerpApi key is configured, the scraper asks SerpApi's
[Google Scholar Author API](https://serpapi.com/google-scholar-author-api)
for the same profile table instead. Scholar itself is always tried first, so a
day Google does serve the runner costs no search.

To enable it:

1. Sign up at <https://serpapi.com>. The free plan gives 250 searches a month,
   and one search covers up to 100 papers, so the daily crawl uses about 30.
2. Copy the key from <https://serpapi.com/manage-api-key>.
3. In this repository's **Settings → Secrets and variables → Actions**, add a
   repository secret named `SERPAPI_API_KEY` with that key.
4. Run the workflow once by hand (**Actions → Daily citation update → Run
   workflow**) rather than waiting for the next scheduled slot.

Without the secret the workflow behaves as before: it logs a warning on each
refused run, and the staleness check turns the run red after 48 hours. The key
is never written to logs: it is kept out of `Settings`' repr and scrubbed from
every error message.

### Timezones

Snapshot timestamps are naive local times, and the whole history was recorded
in Seoul time. Runners default to UTC, so the workflow sets `TZ: Asia/Seoul` to
match. Without it every age calculation was nine hours out and reported
snapshots as *negative* hours old. If you relocate this to another timezone,
change that value rather than leaving the two to disagree.

Both `update --skip-if-fresh-hours` and `check` refuse to treat a
future-dated snapshot as fresh, so a timezone mismatch fails loudly instead of
silently suppressing every scrape.

## Configuration

All settings come from the environment; there is no config file to edit.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SCHOLAR_USER_ID` | `RkspD6IAAAAJ` | Google Scholar profile id |
| `SCHOLAR_HOST` | `127.0.0.1` | Bind address |
| `SCHOLAR_PORT` | `8080` | Port |
| `SCHOLAR_DEBUG` | `0` | Flask debug mode |
| `SCHOLAR_DATA_DIR` | `./data/snapshots` | Committed JSON snapshots |
| `SCHOLAR_DATABASE` | `./scholar.db` | Derived SQLite cache |
| `SCHOLAR_AUTO_UPDATE` | `0` | Enable the local daily scheduler |
| `SCHOLAR_UPDATE_HOUR` | `3` | Hour of the local scheduled update |
| `SCHOLAR_UPDATE_MINUTE` | `0` | Minute of the local scheduled update |
| `SCHOLAR_STALE_AFTER_HOURS` | `24` | Age at which startup triggers a catch-up |
| `SCHOLAR_RETRY_AFTER_MINUTES` | `60` | Delay before retrying a failed update |
| `SCHOLAR_TIMEOUT` | `30` | HTTP timeout in seconds |
| `SCHOLAR_USER_AGENT` | Chrome UA | Request user agent |
| `SCHOLAR_SERPAPI_KEY` | unset | SerpApi key, used when Google refuses the direct scrape |

`SCHOLAR_HOST` defaults to localhost deliberately. The app has no
authentication and its update endpoint triggers outbound scraping, so bind it
to `0.0.0.0` only on a trusted network, and never together with
`SCHOLAR_DEBUG=1` — that combination exposes the Werkzeug debugger.

## Chart granularity

The trend chart groups snapshots into calendar buckets: `daily`, `monthly`,
`quarterly` (labelled like `2025-Q3`), or `yearly`. Because scrapes are
irregular, each bucket is represented by its *last* snapshot, and the change
shown is the movement since the previous bucket. A bucket with no snapshots is
absent rather than zero, so a gap is visible instead of being drawn as a flat
stretch.

The papers table shows each paper's change over the newest day, month, quarter
and year by the same rule. A paper first seen inside that bucket is measured
from its first sighting, so a retitled entry does not count its old citations
as new. The rows add up to the chart's latest bar only while the set of papers
is stable: when Scholar merges or renames an entry, the chart, derived from
totals, is the authoritative figure.

## API

The Flask server exposes these; the static build writes each one to a file
under `api/` so the published dashboard needs no backend.

| Endpoint | Static file | Returns |
| --- | --- | --- |
| `GET /api/summary` | `api/summary.json` | Totals, recent change, top papers |
| `GET /api/trends?granularity=…` | `api/trends/<g>.json` | Totals and change, bucketed |
| `GET /api/papers` | `api/papers.json` | Every paper with its trend |
| `GET /api/analytics` | `api/analytics.json` | Aggregate metrics |
| `GET /api/status` | `api/status.json` | Snapshot count and last update |
| `GET /api/export/citations.csv` | same path | History as CSV |
| `GET /api/export/papers.csv` | same path | Per-paper history as CSV |
| `GET /api/paper?title=…` | — | One paper's detail (server only) |
| `POST /api/update` | — | Scrape now (server only) |

The static files are generated by calling these endpoints through Flask's test
client, so the published site cannot drift from the live API.

## Development

```bash
pytest        # 137 tests, no network access
ruff check .
ruff format .
```

CI runs both on Python 3.11 and 3.12.

`.claude/launch.json` defines two preview servers: `scholar-dev` (Flask on
8090) and `pages-preview` (the built static site on 8099).

## History

Earlier versions stored one pickle per snapshot in `history/` and one CSV of
changes in `difference/`, and ran as a launchd service on a Mac. Those folders
are gitignored and remain untouched as a backup; `scholar-counter migrate`
imports them. Two bugs were fixed in the move:

- **Change ignored removed papers.** The old CSVs summed per-paper increases
  among papers *currently* listed. When Scholar merged an entry away, its
  citations left the total but not the reported growth — on 2026-05-18 that
  read `+80` against a real `+46`. Change is now derived from totals.
- **Titles containing commas corrupted the CSV**, which was written with a bare
  `"%s, %s"` format.
