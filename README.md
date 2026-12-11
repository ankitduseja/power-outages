# BESCOM Scheduled Power Outages Tracker

Automated, free, open-source tracker for **BESCOM / KPTCL scheduled power outages** in Bengaluru & Karnataka.

BESCOM publishes planned maintenance lists in inconsistent formats (Excel `.xlsx`/`.xls`, multi-page `.pdf`, `.docx`, or daily press announcements). This project uses **GitHub Actions + Gemini API (free tier)** to parse those schedules once, deduplicate them across sources, and publish clean **JSON** and **iCalendar (`.ics`)** feeds to **GitHub Pages** so anyone can subscribe in Google Calendar, Apple Calendar, or Home Assistant.

---

## Features

* **Two Complementary Sources (Zero Duplicates):**
  1. **Official BESCOM Portal (`bescom_portal`):** Monitors BESCOM's planned-outage pages (`319` KPTCL Works & `320` BESCOM Works), with automatic fallback scanning of BESCOM's sitemap & homepage if page URLs move. Files are **SHA-256 hash-gated**, so AI parsing only runs when a brand-new or updated document appears (~1–4 calls/month).
  2. **Daily Press / News RSS Check (`web_news`):** Monitors free Bing News & Google News RSS feeds for Bengaluru BESCOM power-cut announcements, hash-gates seen article URLs, and parses only brand-new articles with Gemini (100% free tier — no paid search grounding required).
  3. **Canonical Deduplication:** Matches events by date, overlapping time window, and normalized substation/area keys. Official portal records take precedence over news articles while merging both source attributions into a single event.
* **Explicit Source Attribution on Every Event:** Every JSON entry, `.ics` calendar event (`SUMMARY`, `DESCRIPTION`, `URL`), and web UI card clearly states whether it came from **BESCOM Portal**, **News / Press**, or **BESCOM Portal + News**, with clickable source links.
* **Per-Substation & Per-Division `.ics` Feeds:** Upstream 220 kV outages are automatically mapped to all listed downstream 66/11 kV substations so subscribers don't miss upstream maintenance.
* **Health & Breakage Monitoring (`docs/data/status.json`):** Tracks per-source HTTP health, fallback URL drift, parse errors, and `consecutive_failures`. GitHub Actions commits `status.json` first and then exits non-zero if `consecutive_failures >= 2` or any new file hits parse errors — alerting the repo owner automatically.
* **Static Search & Subscribe UI (`docs/index.html`):** Zero-build web app hosted on GitHub Pages to search areas (e.g., *Indiranagar*, *Whitefield*, *Jayanagar*, *Koramangala*, *Malleshwaram*) and copy/open `.ics` calendar links.

---

## Published Outputs (GitHub Pages)

Once GitHub Pages is enabled (Source: `main` branch, `/docs` folder):

| Path | Description |
| :--- | :--- |
| `/` | Interactive Timeline, Bengaluru Area Zones & Heatmap (OpenFreeMap), Monthly Calendar & OS-aware `.ics` subscribe UI |
| `/data/all.json` | Hot window (last 30 days + upcoming) for fast initial page loads |
| `/data/archive/YYYY-MM.json` | Permanent monthly archives (lazy-loaded in Calendar view; never lost) |
| `/data/analytics.json` | Pre-aggregated rollups (monthly totals, hours, day-of-week, hour-of-day, top substations) |
| `/data/stations.json` | Prepopulated Bengaluru substation directory (coordinates, MW/MVA capacity, divisions, areas) |
| `/data/geocode_cache.json` | Cached Bengaluru coordinates for locality/subdivision outage names |
| `/data/index.json` | Directory of all divisions & substations with `.ics` paths |
| `/data/status.json` | Scraper health, consecutive failure count, and parse errors |
| `/feeds/<country>/<city>/all.ics` | Rolling city-wide calendar (e.g., `/feeds/in/bengaluru/all.ics`; last 14 days + upcoming) |
| `/feeds/<country>/<city>/station/<slug>.ics` | Dedicated per-station calendar (e.g., `/feeds/in/bengaluru/station/indiranagar.ics`; always exists even with 0 active cuts, includes official upstream 220 kV alerts) |
| `/feeds/<country>/<city>/division/<slug>.ics` | Rolling division calendar (e.g., `/feeds/in/bengaluru/division/indiranagar.ics`; never 404s when empty) |

---

## Subscribing to Alerts

### Google Calendar / Apple Calendar
1. Open the GitHub Pages site, select your **Substation** or **Division**, and click **Copy `.ics` URL**.
2. In **Google Calendar** → *Other calendars (+)* → *From URL* → paste the `.ics` URL.
3. In **Apple Calendar** → *File → New Calendar Subscription* → paste the `.ics` URL.

### Home Assistant (Remote Calendar + Health Sensor)
1. Add the built-in **Remote Calendar** integration pointing to your station `.ics` URL (e.g., `https://<user>.github.io/power-outages/feeds/in/bengaluru/station/epip-whitefield.ics`).
2. Optionally add a `rest` sensor pointing to `https://<user>.github.io/power-outages/data/status.json` to get notified if `status != "ok"` or `consecutive_failures >= 2`.

---

## Deploying Your Own Copy (Free)

1. Push this repository to a **public GitHub repository** (public repos get unlimited GitHub Actions minutes + free GitHub Pages).
2. Get a free Gemini API key from [Google AI Studio](https://aistudio.google.com/).
3. In GitHub → **Settings → Secrets and variables → Actions**, add:
   * Secret: `GEMINI_API_KEY`
   * *(Optional)* Variable: `GEMINI_MODEL` (defaults to `gemini-flash-lite-latest`, with automatic live free-model discovery & fallback via `GET /v1beta/models`)
4. In GitHub → **Settings → Pages**, set **Source** to *Deploy from a branch*, Branch `main`, folder `/docs`.
5. Run **Actions → Update BESCOM Outage Schedules → Run workflow** to populate the initial schedules.

---

## Local Development & Testing

```bash
pip install -r requirements.txt

# Run unit tests (no API key needed)
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Live portal discovery dry-run without AI calls (no API key needed)
PYTHONPATH=src python3 -m bescom_outages.cli run --skip-ai --dry-run

# Full run with your own GEMINI_API_KEY
export GEMINI_API_KEY="your-fresh-key"
PYTHONPATH=src python3 -m bescom_outages.cli run --docs-dir docs
```

---

## Disclaimer

This is an independent community tool and is not affiliated with BESCOM or KPTCL. Unscheduled local 11 kV faults and emergency load shedding are not published in advance. For live outages or complaints, call the official 24x7 BESCOM helpline at **1912**.
