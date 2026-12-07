# Jail roster coverage — hourly/daily operation (2026-12-07)

Verified against the live DB (`jail_booking_sources.last_success_at`),
`scripts/ops/audit_jail_freshness.py`, and direct probes of every broken
source (2026-12-07). Supersedes the jail sections of
`docs/coverage-build-plan-2026-12-04.md`.

## Where we actually stand

| Metric | Count |
|---|---|
| Counties registered | 56 |
| Enabled sources | 28 |
| Delivering with bookings, fresh ≤26h | **19** |
| Enabled but blocked source-side | 4 (see below) |
| Enabled, fresh success, 0 bookings ever | 5 (granite, mineral, phillips, pondera, powell — publish no extractable roster) |
| Disabled | 28 |

The 19 delivering counties: Beaverhead, Cascade, Chouteau, Custer, Dawson,
Fallon, Fergus, Flathead, Glacier, Jefferson, Lake, Lewis and Clark,
Missoula, Park, Ravalli, Roosevelt, Silver Bow, Valley, Yellowstone.
(Hill County arrives by email DOCX into the blotter pipeline, not
`jail_bookings` — see schedule notes.)

## What was fixed on 2026-12-07

1. **Wrong-state purge actually run.** `scripts/ops/purge_out_of_state_sources.py`
   had been written but never executed: Garfield (Colorado PDF), Carter
   (Oklahoma), Prairie (Arkansas) were still enabled and ingesting, plus
   Deer Lodge's single junk row ("Main Street Anaconda, Mt"). Purged 105
   rows, disabled all four sources in the DB (code registry already had
   `is_enabled: 0` + notes, so re-seeding cannot re-enable them).
2. **Sanders disabled.** Its `jms_public` inmate-search app is gone (404 at
   both `co.sanders.mt.us` and `sanderscounty.gov`; sheriff page has no
   inmate link). The fetcher POSTed 26 letters to a dead endpoint every run.
   DB + registry disabled with note; now an outreach target.
3. **Glacier fixed (3.7 days stale → landing).** Its WordPress API works
   from curl but dropped Python `requests` every time:
   `RemoteDisconnected` on 3.7 days of 15-minute retries. Cause, proven by
   alternating trials: Glacier's WAF blocks the fetcher's exact UA string
   (`... (KHTML, like Gecko) Chrome/124.0 ...`) — 3/3 fails with that UA,
   3/3 OK with any other. Changed the module UA in
   `fetchers/public_roster_inmate.py`; verified fallon/fergus/roosevelt
   unaffected, glacier fetched 15.
4. **Schedule rebuilt** (`scripts/ops/rebuild_jail_cron.py`, previous
   crontab backed up to `backups/crontab-20261207-034405.txt`). The old
   stack — `*/15` full sweep + six 2-hourly per-county jobs + three daily
   singles + `*/15` Glacier + `*/15` Hill no-op, mostly with no shared lock
   — is replaced by:
   - **Hourly full sweep** at `:07` (`jail_booking_ingest_hourly`,
     `blotter_db_writer` shared lock, `MB_ROSTER_RETRY=1` = 3 attempts with
     backoff per fetch). One observed full sweep ≈ 9.5 min.
   - **Daily backstop sweep** at 01:30 UTC (same command shape) — guarantees
     every enabled source is attempted at least daily.
   - **Freshness check** at `:52` hourly (below).
   Hill County stays on the `email_worker` `*/15` DOCX path (the
   `--county hill` cron job was a documented no-op and is gone). The LEA
   panel roster snapshots every 4h are a separate, already-locked path.
5. **Freshness checker** (`scripts/ops/check_jail_freshness.py`, hourly):
   sweeps exit 0 while counties silently fail, so this reconciles
   `last_success_at` directly. Exit 1 only for *actionable* staleness
   (enabled, >26h, error not matching a known source-side block);
   source-side blocks (agency-disabled public access, Zuercher API 404,
   portal maintenance, site timeouts) are listed but don't fail the job.
   First run: enabled=28, fresh=19, known-blocked=4, empty-ok=5,
   actionable=0.
6. **Outreach drafts regenerated** for all 56 counties
   (`agent-queue/ops/police-blotter-outreach/`, `send_approved: false`).
   Template now also asks for a daily jail-roster copy; per-county
   contact-form URL bug fixed (was a Lake County URL in every letter);
   "County Sheriff Sheriff's Office" duplication fixed. **Nothing has
   been sent.** 11 counties have verified emails in
   `scripts/ops/send_police_blotter_outreach.py:KNOWN_EMAILS`
   (carter, daniels, garfield, granite, hill, liberty, mccone, petroleum,
   pondera, prairie, sweet-grass). Sending needs an explicit go-ahead.

## The 4 enabled-but-blocked counties (source-side, verified 2026-12-07)

| County | Blocker | Posture |
|---|---|---|
| Gallatin | Zuercher portal in **maintenance mode** (HTML shell) | Hourly retry auto-recovers when the county exits maintenance |
| Carbon | Zuercher `/api/portal/inmates/load` → genuine **404** (agency never enabled the public inmates API; portal shell loads) | Hourly retry; fix is an outreach/records request |
| Big Horn | CitizenRIMS public inmate access **disabled by the agency**; detention page links no inmate list | Hourly retry |
| Broadwater | Site **unreachable from this host** (TCP connect/profile fails; parser ready, source in `SKIPPED_SOURCES`) | Hourly skip-record; fix needs a reachable path/proxy or agency fix |

## The 28 disabled counties — honest ceiling

- **Zuercher API never enabled (404 verified):** madison, meagher,
  stillwater, wheatland. Same class as Carbon.
- **Wrong-state / no MT roster (disabled 2026-12-07):** carter, deer-lodge,
  garfield, prairie, sanders.
- **No online roster found (last errors from early Nov, in DB):** blaine,
  daniels, golden-valley, judith-basin, liberty, lincoln, mccone,
  musselshell, petroleum, powder-river, richland, rosebud (476 maintenance
  at last check), sheridan, teton, toole, treasure, wibaux (404 at last
  check). The Dec 4 disabled-roster probe found only false positives among
  these. Growth here is records-request correspondence, not code.
- **Hill:** not disabled-in-spirit — served by email intake (DOCX route +
  LEA panel). Its `jail_booking_sources` row is `is_enabled=0` because the
  scheduled fetcher intentionally skips it.

## Operating rule going forward

- Hourly sweep is the heartbeat; the 01:30 sweep is the daily guarantee;
  the `:52` checker is the alarm. A county is "updated" only when
  `last_success_at` moves — never trust a sweep's exit code.
- Re-audit after any county site redesign:
  `venv/bin/python3 scripts/ops/probe_broken_counties.py` pattern +
  `scripts/ops/audit_jail_freshness.py`.
