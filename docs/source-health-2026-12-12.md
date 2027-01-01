# Source health & coverage telemetry — 2026-12-12

## What this adds

Every enabled ingest source is snapshotted every 6 hours into
`source_health_snapshots` with:

* `last_new_record_at` — when the source first produced a row that was not
  already in the database (re-fetches do not reset this);
* `last_fetch_at` / `last_error` — the tracked fetch/last run;
* `http_status` / `http_note` — a throttled live probe of the source URL
  (jail 6h, all other families 24h; 401/403 is recorded as `bot_blocked`);
* parsed-field completeness over the last 30 days, with an all-time baseline
  stored in memory for the run: jail charges/names/dates/agency, blotter
  details/incident type, court charges/dispositions/defendants, and the
  equivalent fields for code violations, civil filings, and license boards.

`/admin/operations/source-health` shows the latest snapshot per source with
filters, plus every open alert. The sidebar link is **Source Health**.

## Alert thresholds

| Family | Warning | Stale | Notes |
|---|---|---|---|
| jail | 24h | 48h | County-facing rosters |
| blotter | 24h | 48h | County-facing police feeds |
| court | 48h | 72h | Statewide court feeds |
| code_violations / civil_filings / license_sanctions | 72h | 168h | Not daily feeds |

Completeness alerts fire when a metric is below its floor **and** either there
is no baseline or the metric is more than 25 points below its own baseline.
Floors: jail charges 20% / names 95% / agency 95%; blotter details 80% /
incident type 50%; court charges 50% / disposition 50% / defendant 95%. This
avoids alerting permanent publisher limitations (e.g. a jail feed that never
publishes charge text) while still catching a parser that regresses from a
previously complete feed.

HTTP 5xx or network/timeout errors are `failing`; 401/403 are `bot_blocked`
and are treated as external blocks (status `blocked`), not parser failures.
Known external jail errors (agency-disabled CitizenRIMS, Zuercher endpoint
missing, maintenance mode, DNS/timeout) are shown as `blocked` and do not page.

### Coverage gaps

Never-run sources in slow registries (civil filings, code violations, license
boards) are collapsed into one coverage-gap alert per family once 5+ sources
are affected, instead of one alert per source. Per-source rows resolve as
superseded and stay in `source_health_alerts` as history, and the gap repeats
once per reminder interval. On 2026-12-12 this collapsed 56 civil-filing and 5
code-violation never-run alerts into two gap alerts.

## Operations

```bash
# Collect (probes due sources), print a table, store snapshots
cd /opt/montanablotter
venv/bin/python3 -m services.ops.source_health

# Machine-readable / no probes (reuse cached HTTP)
venv/bin/python3 -m services.ops.source_health --json
venv/bin/python3 -m services.ops.source_health --no-probe

# Evaluate alerts (refreshes data telemetry, then opens/reminds/resolves)
venv/bin/python3 -m services.alerts.source_health
venv/bin/python3 -m services.alerts.source_health --dry-run
venv/bin/python3 -m services.alerts.source_health --force-reminder
```

Cron (installed from `crontab.txt`) runs the collector at `:06`/`:36` and the
alert evaluator at `:07`/`:37` every 6h. Reminders repeat every 24h
(`source_health_alert_repeat_hours` in `app_settings`).

Alerts are stored in `source_health_alerts` (one open row per
`source_key` + `alert_kind`) and resolve automatically when the source
recovers. The first run after deploy is intentionally noisy: it reports every
enabled source that has never produced a row or has been stale.

## Initial state observed 2026-12-12

146 tracked sources: 13 jail ok, 2 jail lagging, 5 jail stale, 2 jail
incomplete at the first pass (both later suppressed as all-time publisher
limitations), 17 jail blocked by external agency/portal limits, 11 disabled;
6 blotters (4 ok, 1 lagging, 1 Billings stale); 9 court sources (6 pending
new feeds, 3 stale); 5 code-violation and 56 civil-filing registries with no
rows ingested yet; 14 license boards (6 no-data, 8 stale since the 2026-11-11
sync). The first alert email covered those 78 open items, with the 56 civil
and 5 code gaps summarised in the body and listed individually in the admin
table.