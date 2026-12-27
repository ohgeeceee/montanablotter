# mtblotter.com Admin Panel Rebuild — Report

Date: 2026-12-26  
Scope: Parts 1–3 (Command Center, core admin modules, social/system/security/delivery)  
App: `/opt/montanablotter` (Flask + SQLite + Gunicorn behind nginx)  
Service: `mtblotter.service` (active)

## 1. Architecture

- **Application:** Flask app in `/opt/montanablotter/app.py`, admin blueprint package in `blueprints/admin/`.
- **Database:** `/opt/montanablotter/blotter.db` (SQLite, WAL-compatible; admin backup uses SQLite online backup).
- **Admin shell:** dark Newsroom Operations Command Center at `/admin/command-center`, with collapsible mobile sidebar, topbar search/quick actions/status/logout, KPI cards, health panel, activity feed, module launchers, refresh action, toasts, and Denver time.
- **Core modules:** support triage, social/Meta poster, site controls/B2B, system health/backups/audit, ingestion/blotters.
- **Public site:** unchanged data surfaces; site banners, maintenance window, and settings are rendered through `public_page_base.html` / `site_controls.py`.
- **Security model:** existing admin auth/session plus a global `/admin` access hook; `/admin/api/*` returns JSON `401` for anonymous requests while page routes redirect to login. CSRF tokens are enforced on admin POSTs; new SQL is parameterized; Jinja autoescapes output. No `.env` secrets or raw Meta tokens are rendered.

## 2. New / changed routes

### Newsroom Command Center
- `GET /admin/command-center` — dark dashboard with:
  - total records, today’s Denver arrests/bookings, active warrants, pending tickets, counties updated in 24h;
  - health rows for county scrapers, mail triage, Discord/support triage, Facebook poster, and SQLite/disk;
  - recent records/tickets/errors feed;
  - module launchers for Blotters, Ingestion, Support Triage, Social & Meta, Site & B2B, Health & Backups, Audit Log, Users;
  - Denver clock, refresh button, mobile sidebar drawer, toasts, and loading state.
- `GET /admin/api/command-center/dashboard` — JSON stats/health/feed for authenticated admin clients.

### Social / Meta
- `GET /admin/content/social/poster` — existing Facebook poster panel with last post/status, today’s preview, dry-run, and Publish Now with confirmation modal.
- `GET /admin/content/social/platform-recap.csv` — new platform CSV: `platform,status,count` for `social_posts_log` and `social_share_log` for the current America/Denver day.
- `GET /admin/api/social/platform-recap.csv` — same platform CSV without attachment headers.
- Poster page now includes an **IG / TikTok platform recap** table and CSV/API CSV links.

### Records Manager
- `GET /admin/operations/records` — filter by text, county, date range, incident type, normalization status, and blotter; paginated; summary counts; export CSV.
- `POST /admin/operations/records/create` — manual record creation against an existing blotter, with audit log.
- `GET/POST /admin/api/records/<id>` — quick-edit JSON API used by the modal; writes are CSRF-protected and audited.
- `POST /admin/operations/records/bulk` — set normalization status or delete selected records with audit.
- `POST /admin/operations/records/<id>/delete` — single-record delete with audit.
- `GET /admin/operations/records/export.csv` — metadata-only CSV export with active filters.

### Manual jail retries (Source Health)
- `POST /admin/operations/source-health/retry/<slug>` — queues `jail_bookings.py --county <slug>` through `job_runner.py` in the background, serialized behind the shared `blotter_db_writer` lock, with a 15-minute timeout and 10-minute dedupe window.
- `GET /admin/operations/source-health/log/<job_name>` — tails the last 200 lines of a manual retry log.
- Source Health shows a **Retry** button for enabled jail sources that are stale/lagging/failing/never-run/no-data/incomplete/degraded, plus a recent manual-run history table.
- A **Retry all N zero-fetch sources** action queues one background retry per eligible source, skips disabled/recent sources, and audits both individual and bulk actions.
- Writes are CSRF-protected and audited as `source_health.jail_retry`; unknown, disabled, or concurrent retries are rejected without spawning.

### Zero-fetch detection in Source Health
- `jail_booking_runs` now feeds a consecutive successful zero-row streak (`zero_fetch_streak`) and latest fetch count (`last_fetch_count`).
- Three or more consecutive successful zero-row runs add an issue (`0 fetched in N consecutive successful runs`) and downgrade an otherwise healthy/lagging source to `incomplete`; blocked sources are not reclassified.
- Additive `source_health_snapshots` columns `last_fetch_count` and `zero_fetch_streak` persist the diagnostics; the Source Health page shows a **Fetch** column (`0 fetched × N runs`).
- `ensure_schema` adds the columns with guarded `ALTER TABLE`; no existing rows are rewritten.

### Existing / Part 2 modules verified
- `/admin/support`, `/admin/support/<id>` — support triage tabs, detail, redact/remove, Discord resend, reply templates, audit.
- `/admin/system/site` — banner/announcement/maintenance/SEO/B2B CRUD.
- `/admin/system/health` — logs, readable crontab, backups/audit, SQLite/disk status.
- `/admin/operations/ingestion`, `/admin/operations/blotters`, `/admin/operations/warrants`, `/admin/system/users`, `/admin/system/audit` — existing admin surfaces.

## 3. Modified / added files

- `app.py` — anonymous API 401 handling, maintenance-mode guard, public banner/settings context.
- `blueprints/admin/__init__.py` — registers site controls, social, support, and ops health; initializes public settings context.
- `blueprints/admin/command_center.py` — command-center dashboard/API data helpers (counts, Denver-day bounds, health, activity, module cards).
- `blueprints/admin/social.py` — platform recap helper and platform CSV routes; `Response` import.
- `blueprints/admin/support.py`, `site_controls.py`, `ops_health.py` — Part 2 modules.
- `templates/admin_newsroom.html`, `static/admin-newsroom.css` — new command-center shell and styling.
- `templates/admin_social_poster.html` — IG/TikTok platform recap section and CSV/API links.
- `templates/admin_base.html` — command-center entry in the Operations navigation.
- `templates/public_page_base.html` — site banner injection.
- `templates/admin_health.html`, `admin_site.html`, `admin_support.html`, `admin_support_detail.html`, `maintenance.html` — Part 2 admin pages.
- `static/admin-site.js`, `static/admin-social.js` — Part 2 page behavior.
- `tests/test_admin_command_center.py` — dashboard/API/auth/secret-leak tests.
- `tests/test_admin_social_platform_recap.py` — platform recap page/CSV/auth tests.
- `tests/test_admin_part2_modules.py` — Part 2 module tests.
- `blueprints/admin/records_manager.py`, `templates/admin_records_manager.html`, `static/admin-records.css` — Records Manager CRUD/quick-edit/bulk/export.
- `tests/test_admin_records_manager.py` — records manager page/API/bulk/export/XSS/CSRF/delete tests.
- `tests/test_admin_source_health_retry.py` — manual retry queuing/audit, CSRF, disabled/unknown rejection, dedupe, log tail, and page rendering.
- `tests/test_source_health_zero_fetch.py` — consecutive zero-fetch streak, latest fetch count, issue text, and persisted diagnostics.

## 4. Backups and rollback

Created before this deploy:

- `/opt/montanablotter/backups/blotter.db.pre-command-center-20261226T192305Z` (354 MB SQLite snapshot)
- `/opt/montanablotter/backups/code-pre-command-center-20261226T192305Z.tar.gz` (13 MB app/code snapshot)

Rollback (stop service first; restore DB and code):

```bash
cd /opt/montanablotter
sudo -n systemctl stop mtblotter
cp backups/blotter.db.pre-command-center-20261226T192305Z blotter.db
rm -f blotter.db-wal blotter.db-shm
tar -xzf backups/code-pre-command-center-20261226T192305Z.tar.gz -C /opt/montanablotter
sudo -n systemctl start mtblotter
```

Prior rebuild backup also exists at `/opt/montanablotter/backups/admin-rebuild-20261226T191342Z/`.

## 5. Verification results

- **Syntax:** `py_compile` on modified Python modules passed.
- **Tests (Part 2 + Part 3 + Records Manager + Source Health retry + zero-fetch + Montana Observatory):** `47 passed, 41 warnings in 20.84s`:
  - `tests/test_admin_part2_modules.py`
  - `tests/test_admin_command_center.py`
  - `tests/test_admin_social_platform_recap.py`
  - `tests/test_admin_records_manager.py`
  - `tests/test_admin_source_health_retry.py`
  - `tests/test_source_health_zero_fetch.py`
  - `tests/test_admin_source_health_retry.py` includes incomplete/degraded retry visibility and bulk zero-fetch queueing/dedupe/page-action coverage.
- **Montana Crime Data Observatory:** `services/crime_database/observatory.py` aggregates FBI MTIBRS/NIBRS county-year and agency-month data, recent blotter records, MHP crashes, and 2024 population into separate, explicitly non-additive layers. `/montana-observatory` adds a public historical chart, county snapshot, residual `NOT SPECIFIED` callout, data-quality/coverage table, CSV export, and JSON summary/county endpoints. It is linked from the Crime Data, Crime Database, and MTIBRS Trends pages.
  - The page is on `/sitemap-static.xml`, in the public navigation, and in the exact sign-in-wall exemption list. `/api/montana-observatory/counties` and `/api/montana-observatory/export.csv` both return the same two-row fixture and same field names; the API uses `X-Forwarded-For` test identities only to avoid anonymous quota exhaustion, not production data.
  - `tests/test_montana_observatory.py` covers source separation, the NOT SPECIFIED residual, 2025/10-year county totals, per-100k rates, quality notes, the public page, API county parity with CSV, and absence of sensitive metadata.
- **Command-center tests:** unauth page 302 to `/admin/login`; unauth API 401; authenticated page 200; JSON API 200; counts reflect seeded records/tickets; no forbidden secret markers.
- **Social recap tests:** poster page includes platform recap; CSV returns `instagram,posted,1`, `instagram,shared,1`, `tiktok,failed,1`; unauth CSV 302.
- **Production smoke after restart:**
  - `/` → 200 (68,285 bytes)
  - `/crime-trends` → 200 (15,394 bytes)
  - `/admin/command-center` (authenticated production session) → 200 (22,960 bytes; total records 33,767)
  - `/admin/system/health` → 200 (142,849 bytes)
  - `/admin/support` → 200 (17,892 bytes)
  - `/admin/content/social/poster` → 200 (39,204 bytes; includes IG/TikTok recap, dry-run, publish confirm)
  - `/admin/operations/ingestion` → 200 (78,368 bytes)
  - `/admin/system/site` → 200 (30,834 bytes)
  - `/admin/operations/records` → 200 (180,983 bytes on the production DB)
  - `/admin/operations/records/export.csv` → 200 (`text/csv`, 3,305,441 bytes on the production DB)
  - `/admin/api/records/1` → 200 JSON
  - `/admin/operations/source-health` → 200 with jail Retry controls and manual-run history
  - `/admin` → 302 (dashboard redirect, expected)
- **Unauthenticated probes:** `/admin/command-center` 302 login; `/admin/api/command-center/dashboard` 401 JSON; `/admin/content/social/platform-recap.csv` 302 login.
- **Database:** `PRAGMA integrity_check` = `ok`; `PRAGMA quick_check` = `ok`; records 33,767; support_tickets 11.
- **Crons/scripts:** `crontab -l` intact with 303 entries; scraper job (`20 */6 * * *`), DB backup (`0 3 * * *`), and support IMAP polling (`7-59/5 * * * *`) present. `poll_support_imap.py`, `notify_support_discord.py`, `fetch_mail.py`, `scripts/ops/backup_db.sh` present.
- **Service:** `mtblotter.service` and `nginx.service` active after clean restart.

## 6. Security / data notes

- New code uses `?` placeholders for all SQLite parameters; no string-built SQL in new routes.
- Admin pages redirect anonymous users to login; `/admin/api/*` returns `401 JSON`.
- Meta token is exposed only as a masked suffix (`…last4`) by the existing `meta_public` helper; raw tokens/secrets are not rendered. Tests assert no secret markers on the command center.
- Public crime/incident pages remain metadata-only; no `details`, `officer`, `description`, or `raw_html` exposure was added.
- `blotter.db` was backed up before the restart; integrity checks pass.

## 7. Live publish verification (2026-12-26)

- Pre-publish database backup: `/opt/montanablotter/backups/blotter.db.pre-publish-20261226T203421Z`.
- Published the current daily custom post through `/admin/content/social/poster` (Publish Now + confirmation).
- Queue row `583` → `status=posted`, `posted_at=2026-12-26 20:37:17`, `facebook_post_id=965976219938431_122130014073285535`.
- Facebook Graph API verification: HTTP 200, `created_time=2026-12-26T20:37:14+0000`, permalink present.
- Recorded the publication in `facebook_page_actions` as a posted `admin_poster` action.
- Fixed `facebook_publisher.queue_post` for custom posts: the queue schema requires a valid `posts.id` foreign key, so a custom post now links the latest post as an internal placeholder instead of inserting `0` and returning a 500. Added a regression test for the FK path.
- Post-publish smoke: `/admin/content/social/poster` returns 302 after a successful publish, and the queue row is `posted`.

## 8. Follow-ups / notes

- The requested literal path `/opt/mtblotter/post_to_fb.py` does not exist on this host. The Facebook panel is implemented at `/opt/montanablotter/blueprints/admin/social.py` and `/admin/content/social/poster`; it has last-post status, today’s preview, dry-run, and Publish Now with a confirmation dialog.
- `/admin` itself redirects to the dashboard/operations landing; direct admin pages return 200 for authenticated admins.
- Consider adding a dedicated CI check that fails if `/admin/api/*` ever returns a redirect instead of 401, and a smoke test for the platform CSV when `social_posts_log`/`social_share_log` are empty.

## 9. Growth / conversion work (2026-12-27)

- **Funnel telemetry** (`services/monetization/funnel.py`, `/api/funnel/event`, `/admin/operations/funnel`): CTA clicks, account starts, county/CTA paths, checkout starts, Stripe completions, and page source/plan context. Emails and IPs are hashed; no raw PII in the event row. The admin page gives 30-day event/source counts and recent events.
- **Contextual upgrades**: `/record/<id>` now recommends Plus for recent records and Pro for records older than 12 months; the overlay copies the plan-specific value and CTA. `/county/<slug>` has a free-alerts/Plus upgrade band. `/pricing` now has a full comparison table, a 14-day money-back guarantee, and annual-saving copy.
- **Pro public page**: `/pro` is public, has the 7-day trial, 14-day guarantee, and corrected JSON-LD pricing (`$26`–`$260`). The trial uses Stripe `trial_period_days=7` for new Pro customers only; existing subscriptions are redirected to their billing page.
- **Business/team/API**: `/business` is a public lead-intake page for newsrooms, investigators, and organizations, writing `advertise_sales_leads` with `product='business'`, plus a separate advertising/data-licensing block. It is on the static sitemap and sign-in-wall exemptions.
- **Referral**: `/referral` is a public referral form writing `referral_leads` (referrer, friend, county, message, hashed IP/UA), separate from paid orders. It is linked from `/pricing`, on the static sitemap, and exempt from the sign-in wall.
- **Automated lifecycle emails**: `services/monetization/lifecycle.py` + `scripts/ops/lifecycle_emails.py` send welcome (0–1 day), day 2–3, day 7–14, monthly (per 28-day cycle), and winback (30–60 days after cancellation) to paid/active subscribers. A unique `(email, stage, period_key)` ledger in `lifecycle_emails` prevents duplicates; failed sends are not recorded. Cron runs daily at 09:30 America/Denver with `flock`, logs to `logs/lifecycle_emails.log`, and `--dry-run` is available. Tests cover selection, dedupe, failed sends, and CLI dry-run. Production cron entry is installed; the production DB has the `lifecycle_emails` table and integrity check passes.
- **Tests**: `tests/test_funnel_instrumentation.py`, `tests/test_growth_pages.py` cover the funnel endpoint/admin page, comparison/guarantee, county band, Pro public page/JSON-LD/trial link, business form/lead, and Plus-vs-Pro date logic.
