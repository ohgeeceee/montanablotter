# MHP CAD historical incident log

Montana Highway Patrol publishes a public CAD map at
`https://app.doj.mt.gov/apps/SmartWebClient/CadView.aspx`. The historical view
loads the last 30 days of incidents — crashes, traffic hazards, abandoned
vehicles, stranded motorists, wrong-way drivers, fires and other highway
complaints — into an ASP.NET grid. This fetcher reads that grid, merges it with
the client-side incident payload, and upserts rows into the existing
`crash_incidents` table.

The `/crash-records/` page on the DOJ site is a records-request page (reports
must be ordered by mail); it does not publish incident logs. The CAD app is the
public log.

## What is captured

- Incident number (the CAD ID, e.g. `MHP26CAD142696`).
- Received / dispatched / arrived timestamps (local Mountain Time).
- CAD incident type (`CRASH NO INJURY`, `COMP TRAFFIC HAZ`, etc.).
- District, county, location and cross street from the grid row.
- Latitude/longitude and CAD disposition codes from `grid.cpLocations`.
- DUI flag when a disposition code is an explicit DUI/implied-consent code.
- A JSON copy of the merged raw row in `crash_incidents.raw_html`.

The historical window observed on 2026-12-12 was 2026-11-12 through
2026-12-12: 3,919 grid rows, 3,915 with an incident number, 656 DUI-coded.
Four rows without an incident number are skipped (they also lack coordinates
and codes); a warning is logged.

## DUI detection

DUI is set when any disposition code:

- contains the literal `DUI`, or
- is one of the ACD/implied-consent codes `AD04`, `AD08`, `AD10`, `AD11`,
  `AD12`, `AD20`–`AD26`, `AD90`, `AD94`, or `AD98`.

`AD06` is deliberately not treated as DUI on its own. It is a generic
disposition code that appears on many non-DUI crashes (including slide-offs
and no-injury crashes), and the feed does not publish a code dictionary. Rows
with `AD06` plus `AD04`/`AD12` are flagged because those codes are explicit.
This is why the 30-day sample has 656 DUI-coded rows rather than 1,481 (all
rows containing `AD06`).

MHP does not publish a separate DUI-enforcement-stop feed in this CAD log.
Pure DUI stops are not a distinct incident type here; DUI-coded crashes and
complaints are flagged for the `/crashes?dui=1` view.

## Schema

`crash_incidents` already existed for MHP news items. The fetcher adds these
columns when missing (idempotent):

`district`, `location`, `cross_street`, `dispatch_at`, `arrived_at`, `dui`,
`cad_codes`, plus an index on `(source, occurred_at)`.

`init_db.py` was updated so fresh installs include the same columns. Upserts
are keyed by `external_id` (the MHP incident number); `first_seen_at` is
preserved and `last_updated_at` advances. A re-run after the initial load
reports `new=0 updated=3915 failed=0`.

## Schedule

Live crontab and `crontab.txt`:

```cron
# MHP CAD historical incident log (30-day window, every 6 hours)
27 */6 * * * /usr/bin/nice -n 19 /opt/montanablotter/venv/bin/python /opt/montanablotter/job_runner.py --name mhp_cad --log /opt/montanablotter/logs/mhp_cad.log --workdir /opt/montanablotter --timeout 300 -- /opt/montanablotter/venv/bin/python -m services.ingestion.fetchers.mhp_cad
```

The job is locked by `job_runner` (one instance at a time), runs at low nice
priority, and logs to `logs/mhp_cad.log`. A manual run:

```bash
cd /opt/montanablotter
/opt/montanablotter/venv/bin/python -m services.ingestion.fetchers.mhp_cad --dry-run
/opt/montanablotter/venv/bin/python -m services.ingestion.fetchers.mhp_cad --json
```

`--dry-run` fetches and parses without writing. The normal run writes to
`MB_DB_PATH` (production: `/opt/montanablotter/blotter.db`).

Because the CAD feed retains 30 days, even a daily run would recover a missed
day; every six hours keeps the site's newest incidents fresh.

## Web page

`/crashes` (added to the sign-in wall exemptions and the "Maps & data" nav)
lists the CAD log with filters for county, crash-vs-complaint, DUI-only, and
keyword search. It shows the first 50 rows per page and a details block with
the full CAD description/codes. The route was verified with Flask's test
client against production data: `/crashes` returns 200 with 3,915 rows,
`/crashes?dui=1` returns only DUI-coded rows, and county/type filters narrow
correctly. `/dui` now carries a callout with the current CAD DUI count and a
link to `/crashes?dui=1`.

The gunicorn workers are started with `preload_app = True`, so the new route
and template are not served by the already-running workers until the app is
restarted/deployed. The fetcher and cron work independently of that restart.

## Tests

`tests/test_mhp_cad_fetcher.py` covers timestamp parsing, highway/mile-marker
normalization, DUI code logic (including the AD06 exclusion), record building,
schema migration on a legacy table, and upsert idempotency/first-seen
preservation. Run:

```bash
cd /opt/montanablotter
/opt/montanablotter/venv/bin/python -m pytest -q tests/test_mhp_cad_fetcher.py
```

## Backup / rollback

Production backup taken before the first ingest:

`/opt/montanablotter/backups/blotter.db.pre-mhp-cad-20261212`

To roll back: stop the cron entry, restore that backup, and restart the app. The
CAD files are not stored separately; the rows live in `crash_incidents` with
`source='mhp_cad'`. The next fetcher run re-adds the columns and re-ingests the
30-day window.