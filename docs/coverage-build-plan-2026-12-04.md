# Coverage build plan — police logs, blotters, jail rosters

> **Superseded 2026-12-26.** The live coverage is now in
> `docs/data-coverage-2026-12-26.md`. In particular, Billings is no longer at
> zero: it has 17,023 records after the 2025–2026 backfill. This file remains
> useful for historical source notes, but do not use its current-state claims.

Generated 2026-12-04 by Hermes. Every number below came from the live DB, the
coverage audit (`scripts/maintenance/audit_county_coverage.py`), and direct HTTP
probes against county/city endpoints. Nothing here is estimated.

---

## 1. Where you actually stand

### Jail rosters — the mature track

| Metric | Value |
|---|---|
| Counties registered | 56 / 56 |
| Counties with an adapter route | 55 (Hill is the only exception — served by email intake) |
| Counties switched **on** | 33 |
| Delivering in the last 48h | 28 |
| Enabled but failing | 5 — big-horn, broadwater, carbon, gallatin, sanders |
| **Switched off but with an adapter** | **22** |
| Rows in `jail_bookings` | 4,751 |

Coverage audit of the 56 registered `roster_url`s (generic parser):

- `has_data` — **16**
- `reachable_empty` (HTTP 200, parser finds no roster) — **35**
- `unreachable` — **5** (broadwater connect timeout, lewis-and-clark 403,
  powell 403, rosebud 476 Maintenance Mode, wibaux 404)

The gap between "16 has_data" and "28 delivering" is the dedicated per-county
adapters doing work the generic parser cannot.

### The 22 switched-off counties are mostly not fixable by code

`scripts/ops/probe_disabled_rosters.py` (new, committed) bypasses the enable flag
and calls the real fetch path for each one. Result:

| Outcome | Count | Meaning |
|---|---|---|
| Would yield records | 2 — blaine, toole | **both false positives** ("Chinook, Harlem", "Shelby, Mt" parsed as person names) |
| Reachable but 0 rows | 20 | page loads, no roster data on it |
| Maintenance mode / WAF | 6 | madison, meagher, stillwater, wheatland (Zuercher endpoint missing), rosebud (476), wibaux (404) |

Verdict: **the online-roster ceiling is essentially reached.** 28 counties publish
something extractable; the rest either publish nothing, block bots, or have a
portal in maintenance. More parsing code will not move this number. Growth on
this track has to come from correspondence, not scraping:

- 4 counties confirmed to publish no inmate list at all: granite, mineral,
  phillips, pondera.
- `scripts/ops/send_police_blotter_outreach.py` exists, holds 56 county names but
  only **11 verified email addresses**, and `emailed_agencies` is **empty** — the
  outreach has never actually run.

### Police logs / blotters — the real gap

Only **4 of 56 counties** produce blotter records:

| County | Source | Records | Implementation |
|---|---|---|---|
| Gallatin | Bozeman PD ArcGIS (2 feeds) | 5,866 | `fetchers/bozeman.py` — working |
| Missoula | City-County Daily Public Report | 2,792 | `fetchers/missoula.py` — working |
| Flathead | Whitefish PD blotter PDFs | 1,130 | `fetchers/whitefish.py` — working |
| Hill | Havre DOCX via email | 307 | email intake |

`fetchers/mt_blotter.py` declares 14 sources; 9 are `enabled=False` and at least
three of those are **stubs that only log**: `billings.py`, `great_falls.py`,
`helena.py` ("needs endpoint discovery"). Their registered URLs are mostly
invented patterns:

- `billingsmt.gov/police-department/police-blotter` → **404**
- `helenamt.gov/police-department/police-blotter` → **403** (WAF)
- `greatfallsmt.net/police-department/police-blotter` → **timeout** (no route from this box)
- `kalispell.com/police-department/police-blotter` → **301** → `/199/Public-Communications`, blotter page gone

### Warrants / court (adjacent, for context)

- `warrants`: 6,506 rows across **6 counties** — Lewis & Clark 4,296, Flathead
  1,676, Rosebud 434, Ravalli 63, Sheridan 24, Jefferson 13.
- `court_events`: **14 rows total**. `court_refresh` logs "Portal unreachable"
  every run. Effectively dead.
- `public_salaries`: **0 rows**.
- `license_sanctions`: 31 rows.

---

## 2. The one finding that changes the plan

**Billings publishes an incident-level NIBRS feed and you ingest none of it.**

Montana's largest city (Yellowstone County, ~120k) currently contributes 0
records. The feed:

```
https://billingsgis.com/hosting/rest/services/Hosted/Crimes_dashboardview_b63116d79f0e4b4b82e3493aa124d6b6/FeatureServer/0
```

- **18,440 records**, layer name `Crimes`
- 52 fields including `callid`, `offenseid`, `nibrscode`, `nibrsoffense`,
  `nibrsgroup`, `statute`, `fulladdr`, `city`, `zip5`, `beat`, `district`,
  `division`, `neighborhood`, `occufrdate`, `reportdate`, `casestatus`,
  x/y coordinates
- Public, keyless, no bot wall, JSON

This is the same shape as the Bozeman ArcGIS feed you already parse successfully,
so `fetchers/bozeman.py` is a near-drop-in template. Replacing the 77-line
`billings.py` stub with a real ArcGIS fetcher is the highest value-per-hour work
available anywhere in this codebase — it would roughly double blotter coverage
by adding the state's biggest jurisdiction.

Verify it yourself in one line:

```
curl -s 'https://billingsgis.com/hosting/rest/services/Hosted/Crimes_dashboardview_b63116d79f0e4b4b82e3493aa124d6b6/FeatureServer/0/query?where=1%3D1&returnCountOnly=true&f=json'
```

Billings also exposes `CrimeStats` (473 weekly aggregate rows) and `Beat`,
`District`, `Division` boundary layers — useful for a trends page later.

---

## 3. Infrastructure bug found and fixed

`/tmp` was **3.2 GB of 3.9 GB full**, entirely
`/tmp/snap-private-tmp/` — leftover Playwright Chromium profile directories. This
is the known tmpfs leak in this repo, and it was actively breaking browser-based
fetchers: the 04:49 sweep's failures were `playwright._impl._errors.TargetClosedError:
Target page, context or browser has been closed`, which reads like a dead county
but is the box being out of RAM.

Cleared, 3.2 GB reclaimed. `scripts/ops/cleanup_playwright_profiles.sh` is in
root's crontab at 04:30 daily but clearly does not keep up. Worth checking
whether it skips when the pattern doesn't match — it has been allowing
accumulation.

---

## 4. Prioritized backlog

### Tier 1 — highest value, days not weeks

1. **Billings blotter** (Yellowstone) — real ArcGIS fetcher replacing the stub.
   ~18.4k records. Template: `fetchers/bozeman.py`. Add to `mt_blotter.SOURCES`
   as enabled, schedule it, verify row counts land in `records`.
2. **Great Falls + Helena** — both are WAF'd or unroutable from this server.
   Confirm whether each city publishes incident-level data at all before writing
   code; a 403 means "needs browser fetcher", a missing feed means "records
   request". Do not build against a guessed URL.
3. **Kalispell** — the registered URL is dead (redirects to a communications
   page). Confirm whether Kalispell PD still publishes a blotter anywhere before
   spending time on it.

### Tier 2 — fixes, not new features

4. **Enable the 5 failing enabled counties** where the block is external:
   - `gallatin` — Zuercher portal in maintenance mode (county side). Retry later;
     do not touch the adapter.
   - `carbon`, `madison`, `meagher`, `stillwater`, `wheatland` — "Zuercher API
     endpoint not found". Verify each portal actually is Zuercher before assuming
     upstream breakage; the repo has misclassified counties as Zuercher before
     (carbon).
   - `broadwater` — TCP connect times out from this host. Parser is ready.
   - `sanders` — 404, needs a fresh roster URL.
   - `big-horn` — agency disabled public inmate access. Not fixable; keep off and
     say so on the page.
5. **Config drift**: `rosebud` and `lincoln` are enabled in code but `is_enabled=0`
   in the DB. `_ensure_tracked_sources` deliberately preserves the DB flag, so
   they stay dark forever until someone updates the column. Decide one way and
   record it.
6. **Fix the generic parser's false positives** — it emits `person_name="Shelby, Mt"`.
   A one-row junk county is worse than an honest zero, because it reports `ok`.

### Tier 3 — coverage that needs people, not code

7. **Run the records-request outreach.** 11 verified emails exist of 56 counties;
   `emailed_agencies` is empty. Send in small batches, log every send, and track
   replies. This is the only route into the 20 counties that publish nothing
   machine-readable.
8. **Court data** — `court_events` at 14 rows with `court_refresh` failing every
   run is a bigger absolute gap than any single county, if court coverage is part
   of the product.

---

## 5. Commands that matter

```bash
# full coverage audit (read-only, ~2 min)
cd /opt/montanablotter && PYTHONPATH=/opt/montanablotter \
  venv/bin/python3 scripts/maintenance/audit_county_coverage.py

# what would the switched-off counties actually yield?
cd /opt/montanablotter && PYTHONPATH=/opt/montanablotter \
  venv/bin/python3 scripts/ops/probe_disabled_rosters.py --county rosebud,teton

# per-county freshness (the only trustworthy signal — sweep exit 0 means nothing)
# join jail_booking_sources.last_success_at / latest_error, flag >2 days or NULL

# one county, after fixing its adapter
PYTHONPATH=/opt/montanablotter venv/bin/python3 \
  services/ingestion/jail_bookings.py --county <slug>
```

Caveat learned the hard way and now in the skill: a sweep exits 0 while
individual counties print `fetched=0` and are skipped, and
`scheduled_job_state.last_status` stays `ok`. Reconcile against
`jail_booking_sources.last_success_at`, never against the job summary.
