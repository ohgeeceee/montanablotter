# Gotchas

Hard-won lessons. Append with a date; don't delete — strike through if obsolete.

## Repo & secrets

- **This repo is PUBLIC** (`ohgeeceee/montanablotter`). No secrets, no `.env`, no
  `*.db`, no logs, no real PII — ever. gitleaks runs in CI (`.gitleaks.toml`) and
  `git_sync.sh` scans before pushing.
- An old fine-grained PAT lived in a git remote URL until 2026-11-16. If you find a
  credential anywhere in history, treat it as compromised: scrub + tell the owner to
  revoke.
- Chat interfaces can mangle `+`/`/` in pasted keys. Share keys as downloadable
  files, not pasted text (burned us 2026-11-16).
- **Gitleaks baseline (2026-11-30):** `gitleaks git --config .gitleaks.toml
  --redact` reports one historical `generic-api-key` finding in
  `templates/remove_my_name.html:82`, introduced by `1bb63eea` (2026-11-14).
  Redacted output identifies it as a publishable key; keep the value out of agent
  notes. The host has no installed `gitleaks` binary. For a one-off scan, the
  official v8.30.1 Linux x64 tarball passed its published SHA-256 check and ran
  from `/var/tmp`; `/tmp` failed with a write quota error.

## Deploys & ops

- **Pushing to `main` deploys to production in ~2 min** and restarts the app via
  `git_sync.sh`. Never push untested code "to see if it works" — there is no staging.
- Doc drift is real: older docs say `/root/montanablotter` + `montanablotter.service`;
  production is `/opt/montanablotter` + `mtblotter.service`, user `ubuntu`
  (see `active-context.md`).
- **SQLite is in WAL mode.** Never `cp` a live DB; use `scripts/ops/backup_db.sh`.
- Two page-view stores exist: the `page_views.db` file and a stale `page_views`
  table inside `blotter.db`. Use the file.

## Codebase

- `app.py` is a ~660 KB monolith. New routes go in `blueprints/`, new domain logic in
  `services/` — don't grow the monolith.
- Root has scattered `test_*.py` one-offs and `.bak` files; the real suite is
  `tests/`. Run `./venv/bin/python3 -m pytest` before pushing code.
- Tests must patch `DB_PATH` to a temp DB. Never run anything against production
  `blotter.db` from a test or a REPL experiment.
- ~~`/alerts` 500 from `import alert_dispatcher`~~ Fixed (2026-11-19 audit).
- ~~**Duplicate `/pricing` route (2026-11-19)**~~ Removal staged in
  `agent-queue/dev/2026-11-19-paywall-warrant-scope/` (apply on vm2778).
  `/pricing` and `/checkout/<plus|pro>` live in `blueprints/bail_bond_ads.py`.
- ~~**Docs quote dead prices (2026-11-19)**~~ Resolved: owner confirmed the live
  page (Plus $7.99/mo, $79/yr; Pro $26/mo, $260/yr) and the docs were updated.
  Sources of truth: `templates/pricing.html` and the price IDs in
  `blueprints/payments.py`.
- ~~**`/record/<id>/source` bypasses the paywall (2026-11-19)**~~ Fix staged in
  the same queue draft (owner approved): source PDFs enforce
  `preview_allowed(resource_type='source_pdf')` and redirect to the gated
  record page when the preview budget is exhausted.
- **Warrant scope model (2026-11-19):** warrants = Pro + standalone
  `warrant_access` add-on; Plus excluded. Buyers from before the fix were stored
  as `plus` — `scripts/maintenance/2026-11-19-fix-warrant-access-plans.py`
  restores them (dry-run first, then `--apply`).

## Monetization / Stripe

- **Live price verification (2026-11-26):** the legacy default checkout price IDs
  bill Plus/Pro at $5.99/$19.99 monthly and $59/$199 annually even though the
  owner-confirmed display prices are $7.99/$26 and $79/$260. Standard and Black
  Friday checkouts now share an inline-price catalog with the correct amounts;
  the mismatch was fixed for new checkouts on `52a6238a`, without changing
  existing subscriptions. Retrieve live `Price` objects before advertising or
  changing a checkout offer.
- **Stripe `2026-11-18.endive` API:** `PromotionCode.create` requires
  `promotion={'type': 'coupon', 'coupon': coupon_id}` instead of the legacy
  top-level `coupon` parameter. Coupon `applies_to` is includable; retrieve with
  `expand=['applies_to']` to verify product restrictions. Newly created price IDs
  also proved intermittently unavailable to Checkout despite successful reads;
  campaign checkout uses inline annual `price_data` on the existing products to
  avoid that replication dependency.

## Facebook publishing

- **Custom posts (2026-11-26):** `queue_post(content_type='custom')` is not
  compatible with the current `facebook_post_queue` schema: `post_id` is NOT NULL
  and has a foreign key, so both NULL and `0` fail before any API request. For a
  one-off owner-approved custom photo post, publish directly through the existing
  page settings and record the result in `facebook_page_actions`; verify the post
  through Graph API afterward. Do not leave a queued row that could auto-publish
  a duplicate.

## Agent fleet

- Multiple agents (Hermes, Codex, Kimi Code, OpenClaw) commit on the same box. Pull
  before you start; keep commits small and Conventional-Commit formatted to make the
  2-minute sync painless.
- Red-tier actions (code changes, restarts, DB writes outside ingestion) need a
  human-approved `agent-queue/` draft per `MISSION.md`.
- **Cron runs as `ubuntu`; `/var/log` is not writable by that user.** A cron redirect
  such as `>> /var/log/civic-publish.log` fails before the command runs, so the job
  looks "missing" in the watchdog. Write cron logs under `/opt/montanablotter/logs/`.
- **`/admin/api/mission-control/heartbeat` requires an admin session**, not just the
  `X-Internal-Mission-Control: local` header (that header only exempts CSRF). Cron gets
  401. For unauthenticated agent events, publish through
  `services.agents.events_bus.publish_agent_event` (Redis); the HTTP heartbeat is for
  interactive agents that already have a session.
- **Sudo is scoped on the VPS** to `mtblotter` and `nginx`/`ufw` commands, not arbitrary
  systemd unit management. The agent-events service runs as a systemd **user** unit with
  lingering (`~/.config/systemd/user/`); the watchdog falls back to the HTTP bootstrap on
  127.0.0.1:8010 when the system unit is inactive. The corrected system unit lives in
  `ops/systemd/agent-events.service` for a future root install.
- **Queue counts must require an `ITEM.md` and exclude `archive/`.** The supervisor and
  digest aggregator originally counted every subdirectory, so historical/non-item dirs
  inflated the backlog. Both now count only real item directories; `archive` is excluded.
- **iCourtCase cookie is empty until captured.** `.env` has `BASE_URLS`/`SEARCH_PATHS`
  but `COOKIE_HEADER` length 0. Run the Playwright capture with `--include-cookies`,
  then the preflight. The wrappers now default to `/opt` and load only the three keys;
  scheduling the ingest before the capture would mark 56 sources with a preflight error.
- **License ingest: PDF works without key; HTML needs a key or a correct page.**
  The old no-key path could write `no_records`; the no-key HTML path now leaves
  rows unchanged when heuristics find nothing. The ODC PDF is extracted without
  the key. Don't point HTML sources at homepages expecting records; use actual
  order/list pages or PDFs.
- **ODC PDF is the no-key license source.** The public-discipline PDF has a
  pdfplumber table with newline-wrapped headers (`DATE\nORDERED`); normalize
  whitespace before matching. The 13 board homepages are not discipline lists;
  point them at order/list pages/PDFs or use a static import.
- **DLI FY24-25 report is aggregate, not individual.** `license_board_statistics`
  stores the 40 board pages / 80 rows (24 mapped to 12 license sources). It has
  complaint counts only. The combined physical-rehab board and State Bar/ODC are
  not in the report; ODC is the separate PDF source. Do not split aggregate
  counts into individual sanctions.


## Blog rendering and Gunicorn reloads

- **Optional blog columns (2026-11-28):** Production `blog_posts` may predate
  `primary_category`; public routes must handle its absence like `/blog` does.
  Regression coverage lives in `test_public_detail_routes.py`.
- **Preloaded app reloads (2026-11-28):** `gunicorn.conf.py` sets `preload_app=True`,
  so SIGHUP can start workers with the old application module. Use a full service
  restart for code deploys and verify a real route afterward.
- **GNU patch temp quota (2026-11-28):** `/tmp` can reject patch output with `EDQUOT`
  even when the filesystem has free space. `TMPDIR=/var/tmp patch ...` uses the
  writable temp directory without changing application data.
