# PFE Radar

An observatory of internship offers in Morocco. PFE Radar collects offers
from public listing sites by itself, extracts the skills and the sector of
each offer, and exposes everything through an API and a dashboard.

**Live:** http://68.210.144.14:8000 — 1,325 real offers in production
(753 from pfedaba.ma, 572 from stagiaires.ma), updated every day,
fully automatically.

## Screenshots

![PFE Radar dashboard](docs/images/dashboard-desktop.png)

Searching "python" — the matching offers, ranked first by Azure AI Search
relevance:

![Search: python](docs/images/dashboard-search.png)

Mobile view:

<img src="docs/images/dashboard-mobile.png" alt="PFE Radar on mobile" width="320">

## Daily automation (Azure VM, systemd timers)

| Time (UTC) | Job | What it does |
|---|---|---|
| 06:00 | `pfe-radar-collect` | Collects the new stagiaires.ma offers (incremental walk) |
| 06:15 | `pfe-radar-sync` | Re-syncs the Azure AI Search index with the database |
| 06:20 | Azure Function `pfe-radar-func` | Serverless timer job: calls the API's protected admin endpoints to re-sync the search index and delete expired offers |
| 06:30 | `pfe-radar-backup` | Uploads a full JSON backup of the offers to Azure Blob Storage |

The API service itself runs under systemd (auto-start, auto-restart).
All timers are persistent: a run missed while the VM is off is caught up
at boot.

## Sources — collected by the system itself, public pages only

- **stagiaires.ma** — the live source. Public pages only, no account.
  The site's robots.txt is respected (path-based URLs only, crawl-delay
  honoured). Offer pages have sequential numeric IDs: the collector walks
  them from a stored watermark, keeps only offers still valid
  (`validThrough` >= today) and stores them. A full-catalogue backfill
  mode (`--force-backfill`) rebuilt the whole catalogue once
  (994 pages → 572 offers kept).
- **pfedaba.ma** — collected through the site's own public JSON API.
  Its stock of 753 offers is in the production database, but daily
  collection is stopped: the site is behind Cloudflare and refuses
  datacenter IPs, so it cannot be collected from the VM. Only sources
  the VM can collect by itself are kept.
- Offers are deduplicated across sources on (title, company, city) and
  upserted on the source's stable ID (`external_id`). Every offer keeps
  the URL of its public announcement (`source_url`).

**No personal data is used.** The dataset never comes from anyone's
application history, emails, saved lists or accounts — only from public
announcements that any visitor of the source sites can read.

## Processing

- **Skill extraction** by keyword matching against a vocabulary of
  59 canonical skills (`app/skills.py`) — no LLM, deterministic.
- **Sector** stored per offer when the source provides it
  (30 distinct sectors in production: Finance, Informatique, RH,
  Marketing, Data Science et IA…).

## Architecture

![PFE Radar architecture](docs/images/architecture.png)

```
stagiaires.ma ──► Collector (VM, daily) ──► PostgreSQL 16 (on the VM)
                                                  │
                          ┌───────────────────────┼────────────────────┐
                          ▼                       ▼                    ▼
                   FastAPI (v0.5.0)      Azure AI Search      Azure Blob Storage
                   + dashboard           index "offers"       daily JSON backup
                          │              (synced daily)       (private container)
                          └──── text search (q) uses AI Search ranking,
                                with an automatic fallback to SQL search
```

- **API** — `GET /health`, `GET /api/offers` (filters `city`, `company`,
  `skill`, `sector`, `q`, date range; sorting; pagination; the
  `X-Search-Backend` header shows which search path answered),
  `GET /api/offers/{id}`, `GET /api/stats` (totals, by source, by sector,
  top skills, offers collected per day), `GET /` serves the dashboard.
- **Admin endpoints** — `POST /admin/sync-search` and `POST /admin/cleanup`
  (deletes offers whose `valid_through` date has passed), both protected by
  an `X-Admin-Key` header and called daily by the Azure Function.
- **Secrets** — the VM's managed identity lets the app read its AI Search
  key and storage connection string from **Azure Key Vault**
  (`pfe-radar-kv01`) at startup; the environment variables remain as an
  automatic fallback.
- **Dashboard** — French, responsive: search, filters (including a sector
  dropdown), coloured sector badges, charts (top skills, offers by
  sector), pagination.

## Data model — `offers`

| Field            | Type         | Notes                                  |
|------------------|--------------|----------------------------------------|
| id               | Integer PK   |                                        |
| external_id      | String       | Nullable; the source's stable offer id — collectors upsert on it |
| title            | String       | Part of the dedupe key                 |
| company          | String       | Part of the dedupe key                 |
| city             | String       | Part of the dedupe key                 |
| sector           | String       | Nullable, indexed; from the source when provided |
| description      | Text         |                                        |
| source           | String       | e.g. stagiaires.ma                     |
| source_url       | String       | URL of the public announcement         |
| published_date   | Date         | Nullable                               |
| valid_through    | Date         | Nullable, indexed; expiry date when the source provides one |
| collected_at     | DateTime UTC | Set automatically at insert            |
| skills           | JSON list    | Filled by the skill extractor          |
| duration_months  | Integer      | Nullable                               |
| raw_reference    | String       | Nullable, pointer to the raw artefact  |

Each collection run is recorded in `collection_runs` (pages fetched,
offers seen / inserted / updated, expired skipped).

## Run it locally

```bash
cd pfe-radar
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

pytest                                # 100 tests
uvicorn app.api:app                   # API + dashboard on :8000

python -m app.collect_stagiaires      # collect new offers
python -m app.collect_pfedaba         # full pfedaba.ma catalogue (from a non-datacenter IP)
python -m app.sync_search             # (re)build the AI Search index from the DB
python -m app.backup                  # upload a JSON backup of the offers to Blob Storage
```

## Configuration

Copy `.env.example` to `.env` and adjust. If `DATABASE_URL` is not set,
the app falls back to a local SQLite file (`pfe_radar.db`), so everything
works with no database server and no API key.

- `DATABASE_URL` — PostgreSQL in production, SQLite locally.
- `AZURE_SEARCH_ENDPOINT` + `AZURE_SEARCH_API_KEY` — when set, the API's
  text search uses Azure AI Search; when unset or failing, it falls back
  to SQL search.
- `AZURE_STORAGE_CONNECTION_STRING` — enables the Blob Storage backup.
- `ADMIN_KEY` — when set, enables the two `/admin` endpoints (requests
  must carry the same value in the `X-Admin-Key` header).
- `KEYVAULT_URI` — when set, the search key and storage connection string
  are read from that Azure Key Vault via the VM's managed identity,
  falling back to the environment variables above if the vault cannot be
  reached.
