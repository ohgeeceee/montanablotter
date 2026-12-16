# Coverage & Freshness Audit — Pilot Ten Counties

**Prepared:** 2026-12-16  
**Scope:** Montana public-records datasets available in the production database, with a pilot candidate list of ten counties.  
**Method:** Direct queries against `blotter.db` (`jail_bookings`, `records`, `warrants`, `court_cases`, `court_filings`, `court_events`, `courts`, `jail_booking_sources`) plus the source-health snapshot documented in `docs/source-health-2026-12-12.md` and `reports/jail_freshness.json` (2026-12-07).  
**Caveat:** This is a database/ingestion audit, not a legal completeness review. Source portals can change; “delivering” means rows were written, not that the roster is complete or accurate.

---

## 1. System-wide snapshot

### Jail rosters

- 56 counties registered in `jail_booking_sources`.
- `reports/jail_freshness.json` (2026-12-07) buckets: 28 fresh ≤2h, 0 fresh ≤24h, 0 stale 1–7d, 9 stale >7d, 4 never-enabled-ok, 15 never-disabled.
- `docs/source-health-2026-12-12.md` snapshot across 146 tracked sources: 13 jail ok, 2 jail lagging, 5 jail stale, 2 jail incomplete, 17 jail blocked by external agency/portal limits, 11 disabled; plus 6 blotters, 9 court sources, 5 code-violation and 56 civil-filing registries with no rows ingested yet, and 14 license boards.
- The two snapshots use different definitions and dates. “Registered” ≠ “enabled” ≠ “delivering.” The pilot/API should expose those states explicitly rather than collapsing them into one “coverage” number.

### Other datasets

- **Incident records:** 18,070 rows; data in 5 counties only — Gallatin (7,814), Yellowstone (4,412), Missoula (3,688), Flathead (1,485), Hill (671).
- **Warrants:** 6,599 rows; data in 6 counties — Lewis and Clark (4,352), Flathead (1,697), Rosebud (434), Ravalli (77), Sheridan (24), Jefferson (15).
- **Court:** 130 cases, 2,593 filings, and 14 events, all tied to three Lewis and Clark courts: Montana Supreme Court (60 cases / 49 filings), Montana Water Court (31 / 909), and Montana Tax Appeal Board (39 / 1,635). The court refresh log reports “Portal unreachable”; court coverage is statewide/specialized, not county trial-court coverage.
- **Other registries:** 56 civil-filing, 5 code-violation, and 14 license-board sources are tracked but have no rows ingested yet.

---

## 2. Pilot candidate ten

Selection rule: rank counties by the number of datasets with data, then by total rows across jail/records/warrants/court. This is a pilot candidate list, not a statement that these counties are fully covered. County keys are normalized from slugs, display names, and court-county values; the underlying inconsistencies are themselves a data-quality item.

| County | Jail bookings | Records | Warrants | Court cases / filings / events | Jail last success | Records last date | Warrants last update | Pilot fit / notes |
|---|---:|---:|---:|---|---|---|---|---:|
| Lewis and Clark | 305 | — | 4,352 | 130 / 2,593 / 14 | 2026-12-15 03:29:09 | — | 2026-12-15 00:30:03 | Strongest multi-dataset county: warrants + court + jail. |
| Flathead | 279 | 1,485 | 1,697 | — | 2026-12-15 03:29:09 | 2026-12-14 | 2026-12-15 00:30:03 | Strong records + warrants + jail. |
| Yellowstone | 1,949 | 4,412 | — | — | 2026-12-15 03:29:09 | 2026-12-08 | — | Strong records + jail; largest jail roster. |
| Missoula | 706 | 3,688 | — | — | 2026-12-15 02:31:50 (refresh failed after retries) | 2026-12-13 | — | Strong records + jail; monitor jail refresh. |
| Gallatin | — | 7,814 | — | — | — (portal maintenance / no current rows) | 2026-12-13 | — | Records-only, highest record volume. |
| Hill | 157 | 671 | — | — | 2026-12-14 13:31:12 (source disabled; email intake) | 2026-12-11 | — | Records + jail; jail source currently disabled. |
| Cascade | 497 | — | — | — | 2026-12-12 05:14:51 (browser target closed) | — | — | Jail only; last success older and erroring. |
| Rosebud | — | — | 434 | — | — | — | 2026-12-15 00:30:03 | Warrants only. |
| Silver Bow | 420 | — | — | — | 2026-12-15 03:29:09 | — | — | Jail only. |
| Ravalli | 363 | — | 77 | — | 2026-12-15 03:29:09 | — | 2026-12-15 00:30:03 | Jail + warrants. |

**Why these ten:** they are the counties with the most data across at least two datasets, plus the largest single-dataset volumes. The list deliberately includes one records-only county (Gallatin), one warrants-only county (Rosebud), and several jail-only counties so the pilot exercises different API shapes and freshness behaviors. It does **not** include every county with a large jail roster (e.g., Jefferson, Roosevelt, Park) because they add less cross-dataset coverage.

---

## 3. Data-quality issues found

- **County key inconsistency:** jail uses slugs (`yellowstone`, `silver-bow`, `lewis-and-clark`); records use display names (`Gallatin`, `Yellowstone`); warrants use `Lewis and Clark`; court uses `courts.county`. An API or join needs a canonical county reference table with slugs, display names, and aliases.
- **Mixed date formats:** `records.date` uses `MM/DD/YY` for some rows and ISO `YYYY-MM-DD` for others; `warrants.issue_date` is often blank; `jail_bookings.booking_at` is separate from `last_seen_at`.
- **Blank warrant issue dates:** most warrant rows have an empty `issue_date`; only Sheridan has a visible issue date (2026-02-19). API responses should not imply a date when the source did not provide one.
- **Court coverage is narrow:** 130 cases / 2,593 filings / 14 events, all in three Lewis and Clark courts. This is not a general county trial-court feed; the court refresh portal is reported unreachable.
- **Jail freshness errors:** Missoula’s last success is followed by “roster refresh failed after retries”; Cascade’s last success is followed by a browser “Target page... closed” error; Hill’s source is disabled but has a recent email-intake success. These need explicit statuses in the API, not silent omission.

---

## 4. Gaps and next actions

1. **Records:** only 5 of 56 counties have incident rows. The highest-value coverage work remains the Billings/Yellowstone ArcGIS feed and other large-city feeds; do not assume the 10-county pilot solves county-wide coverage.
2. **Jail:** 28 sources delivering in the last 48h per the coverage plan, but 5 enabled counties are failing and 17 are blocked/11 disabled per the later source-health snapshot. Fix/verify the specific failures (Cascade browser error, Missoula refresh, Hill disabled/email intake) before relying on them in the pilot.
3. **Warrants:** only 6 counties; Sheridan is stale. The pilot includes Lewis and Clark, Flathead, and Ravalli, which are current.
4. **Court:** the portal is unreachable and all data is in three Lewis and Clark courts. Treat court as a limited/phase-2 API surface; do not market it as statewide trial-court coverage.
5. **Other families:** civil filings, code violations, and license sanctions have registries but no ingested rows. Keep them out of the pilot until ingestion works.
6. **Normalization:** build the county reference table and date/number normalization before the API pilot; the current key/date inconsistencies will otherwise leak into client integrations.
7. **Cadence:** re-run this audit weekly, publish the result, and alert on source-state changes. Track “registered / enabled / delivering / last success” separately.

---

## 5. Recommended pilot use

- Expose the ten counties above, with per-dataset totals and last-success/freshness metadata.
- Show “no data” and “source disabled/stale” states explicitly.
- Use the audit as the baseline for a weekly coverage report and for acceptance tests: expected row counts, last-success dates, and known gaps.
- Re-run the audit after any jail/court/records ingestion change and before publishing the pilot coverage page.