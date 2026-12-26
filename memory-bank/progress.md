# Progress

Completed work, newest first. Move items here from `roadmap.md` when they ship.

## 2026-12

- **2026-12-26 — Montana crime database**: added `/crime-database` with source-separated blotter-record and MHP CAD aggregates, county/monthly tables, severity and charge-category charts, recent safe metadata tables, data-quality checks, CSV exports, and `/api/crime-database/*` endpoints. Added `blueprints/crime_database.py`, safe-field-only tests, sitemap/nav/footer links, OpenAPI paths, and `docs/crime-database.md`. Also fixed `/api/stats/charge-trends` to surface `unclassified` rows and raised the anonymous quota for the `/api/stats/*` chart endpoints.
- **2026-12-26 — Agency records requests**: Helena CFS request emailed to `SSD@helenamt.gov`; Kalispell emailed `cityclerk@kalispell.com` (formal NextRequest may still be required); Great Falls staged in `docs/foia-2026-12-26/great-falls-cfs-request.md` because JustFOIA requires requester credentials. Tracking in `docs/foia-2026-12-26/tracking.csv`; follow-up due 2027-01-09.
- **2026-12-26 — Billings backfill + coverage matrix**: `billings.py` now writes agency attribution and backfilled 12,370 historical NIBRS rows (2025-12-26–2026-12-07; source newest 2026-12-15). Records total 33,654; `/crime-database` totals 39,578 across 56 counties; Yellowstone is 17,023. `/county-coverage` now shows all-time blotter/crash/jail/warrant counts per county. Added `docs/data-coverage-2026-12-26.md` with the source research and gaps. Production at `8e093bbd`, restarted; targeted 41 passed, full 1588 passed, 3 skipped, 10 pre-existing order-dependent failures.
- **2026-12-26 — Crime rates/population**: added `county_population` (2020 base + 2024 Census estimates for all 56 counties, seeded from `data/county_population_mt.csv`), normalized the `LEWIS & CLARK`/`LEWIS AND CLARK` alias, added `records_per_100k`/`crashes_per_100k` to the county API/page, and extended the county CSV. Production at `1754ec48`, restarted; `/crime-database` returns 56 county rows and 8 quality checks; APIs/sitemap 200. Full suite: 1587 passed, 3 skipped, 10 pre-existing order-dependent failures; targeted 40 passed.
- **2026-12-25 — Completion pass**: homepage now surfaces featured case journeys and upcoming court hearings; added `/sensitive-data` policy, `/api/openapi.json` contract, `/api/v1/court-hearings` endpoint, and the warrant-only add-on to `/pricing`. Exposed policy/API docs to anonymous visitors and added regression tests. Full suite: 1572 passed, 3 skipped, 10 pre-existing order-dependent failures (jail-roster-search, memory monitor, server-error repair); targeted suite 26 passed. Production at `808bcf03`, restarted, key pages 200.

## 2026-11

- **2026-11-19 — Paywall decisions implemented**: owner resolved the 4 audit
  questions (prices = live page; map popups stay free; warrants = Pro +
  standalone add-on, Plus excluded; source-PDF bypass fixed). Docs corrected;
  all code changes staged in
  `agent-queue/dev/2026-11-19-paywall-warrant-scope/` (one patch script +
  migration; tests included and verified against the patched logic).
- **2026-11-19 — Paywall audit** (`docs/audits/2026-11-19-paywall-audit.md`):
  9/11 handoff criteria pass; July H1 (warrant API) confirmed fixed; H2
  (source-PDF bypass) confirmed open, fix approved and staged same day.
- **2026-11-19 — Memory bank created** (`memory-bank/`): read/write protocol, active
  context, decisions, gotchas, progress, roadmap, session-log template. Linked from
  `AGENTS.md`.
- **2026-11-17 — Snitch Directory forum restyled** to the archival-ledger system,
  with persisted light/dark toggle.
- **2026-11-16 — Snitch Directory landing redesigned** (archival ledger: paper/ink,
  Trirong/EB Garamond/Space Mono, 50-row state index, live submission counter).
- **2026-11-16 — Backup & deploy pipeline installed** on vm2778: daily WAL-safe local
  snapshots (14-day retention), nightly gpg-encrypted offsite backups to private
  `mtblotter-backups` repo, 2-minute `git_sync.sh` auto-deploy with health-check and
  auto-rollback.
- **2026-11-16 — Secret hygiene pass**: secrets out of systemd units into
  `chmod 600` env files; PAT scrubbed from git remote; server SSH key added to
  GitHub account.

## 2026-03

- **2026-03-05 — Facebook autopost MVP**: queue tables, publisher engine, worker,
  `/admin/facebook` UI, auto-queue hook in summarizer, cron entry.
- **2026-03-05 — Homepage filters fix**: sidebar layout decoupled from Tailwind
  utilities (`templates/index.html`).
