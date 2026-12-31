# Montana police blotter coverage — 2026-12-31

Blotter data lives in the `blotters` table (call-for-service logs, incident reports, and public-report PDFs). This pass checked every county for a daily/periodic police blotter or call-for-service feed and compared it with what is actually ingested.

**239 blotter rows across 6 counties.** Coverage is concentrated: six counties account for every row.

## Counties with blotter data

| County | Agency / feed | Source type | Rows | Latest |
|---|---|---|---:|---|
| Gallatin | Bozeman PD calls-for-service + daily case reports | bozeman_calls_for_service, bozeman_daily_case_reports, pdf | 78 | 2026-12-30 13:40 |
| Flathead | Whitefish PD daily call log (PDF) | pdf | 65 | 2026-12-29 19:25 |
| Missoula | Missoula City-County daily public report | missoula_public_report | 53 | 2026-12-30 09:15 |
| Hill | Havre PD call-for-service PDF (emailed) | pdf | 33 | 2026-12-30 13:15 |
| Yellowstone | Billings PD NIBRS/incident reports + crime mapping | billings_incident_reports, crimemapping | 9 | 2026-12-29 11:07 |
| Cascade | Great Falls crime mapping | crimemapping | 1 | 2026-12-29 18:00 |

## Agencies checked without a daily feed

- **Helena (Lewis and Clark)** — the police blotter page returns 403 to automated fetches and the department publishes incident reports/records requests rather than a daily log.
- **Great Falls (Cascade)** — the police page publishes incident-report forms only; no daily call-for-service feed. One crime-mapping row exists.
- **Butte / Silver Bow** — the law-enforcement page has no public blotter; records requests are behind a login. Silver Bow jail intake is covered separately by the PDF roster pipeline.
- **The `mt_blotter` framework** already carries configs for Great Falls, Billings, and Helena, all disabled with "Needs custom parser". Billings is covered instead by NIBRS incident reports; Helena and Great Falls have no usable feed to parse.
- The remaining counties publish no daily blotter; their public activity data is a jail roster (previous audit) or nothing.

## Why coverage is this narrow

Daily call-for-service logs are published by only a minority of agencies, usually as a PDF email or a public ArcGIS/HTML feed. The ingestion path supports HTML tables, ArcGIS FeatureServers, PDFs, and RSS, so adding an agency is a config/parser change plus a cron entry — not a rewrite. The bottleneck is agencies that do not publish at all.

## Next steps

1. Agency outreach/records requests for Helena, Great Falls, and Butte-Silver Bow if daily logs are needed for coverage.
2. When an agency publishes a feed, register it in `services/ingestion/fetchers/mt_blotter.py` and add a cron entry (the framework and the `blotters` table are already in place).
3. Re-run this audit after any new feed goes live.

_Generated 2026-12-31 from `blotter.db`._
