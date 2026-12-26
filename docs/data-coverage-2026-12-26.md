# Montana data coverage research — 2026-12-26

Snapshot taken directly from `/opt/montanablotter/blotter.db` and the live
`/county-coverage` page. This replaces the stale 2026-12-04 build plan's claim
that Billings had zero blotter records.

## Current data volumes

| Dataset | Rows | County coverage | Latest data |
|---|---:|---|---|
| Blotter records (`records`) | 33,654 | 5 counties: Gallatin, Yellowstone, Missoula, Flathead, Hill | 2026-12-15 |
| MHP crash incidents (`crash_incidents`) | 5,924 | 56 counties | 2026-12-25 |
| Jail bookings (`jail_bookings`) | 6,060 | 25 counties with rows; 56 registered sources | 2026-12-25 |
| Warrants (`warrants`) | 6,664 | 6 counties | latest scrape timestamp |
| Court cases (`court_cases`) | 151 | 3 courts | 2026 |
| Court filings (`court_filings`) | 3,136 | 3 courts | 2026 |
| Court events (`court_events`) | 15 | 3 courts | 2026 |
| Missing persons (`missing_persons`) | 365 | 30+ investigating agencies | current feed |
| Sex offenders (`sex_offenders`) | 6,890 | state registry | current feed |
| FWP violations (`fwp_violations`) | 5 | limited source | current scrape |
| License sanctions (`license_sanctions`) | 31 | limited source | current scrape |

The `/crime-database` combined view now reports **39,578 rows** across 56 counties:
33,654 blotter records plus 5,924 MHP crashes.

## Blotter coverage

County row counts in the live database:

| County | Blotter records | Source |
|---|---:|---|
| Yellowstone | 17,023 | Billings PD ArcGIS NIBRS |
| Gallatin | 9,672 | Bozeman PD calls-for-service + daily case reports |
| Missoula | 4,374 | Missoula City-County daily public report |
| Flathead | 1,716 | Whitefish PD PDF logs |
| Hill | 869 | Havre/Hill DOCX email intake |

The Billings backfill added **12,370 historical rows** on 2026-12-26, bringing
the county from 4,653 to 17,023. The new rows run **2025-12-26 through
2026-12-07**, with the source's newest report dated **2026-12-15**. The feed
has only 10 rows after 2026-12-15, so it is lagging the wall clock by about
11 days; a daily fetch with a 14-day window is the right catch-up mechanism.

The Billings fetcher now writes `agency_name='Billings Police Department'`,
`agency_source='billings_arcgis'`, and confidence 1.0, and it backfills that
attribution on earlier Billings rows. It also publishes district-level location
labels rather than street addresses.

## What the research found

- **Billings is the largest single win.** The ArcGIS layer has 17,934 records
  from 2016-12-17 through 2026-12-15. A 3,650-day dry run fetched all 17,934;
  the historical insert added 12,370 rows.
- **CrimeMapping is not usable right now.** `crimemapping_fetcher.py --all-montana
  --dry-run` returns `MapUpdated: 0 total incidents` and a non-JSON response from
  `CrimeIncidents_Read`. That affects Great Falls, Flathead, MSU, Carbon, and
  Chouteau through that route; it does not affect the existing Billings/other
  sources.
- **Great Falls, Helena, and Kalispell have no usable public incident feed.**
  Official pages are records-by-request, WAF-blocked, or dead/redirected. A
  custom scraper against a guessed URL would be fragile; FOIA/records requests
  or a machine-readable agency agreement is the realistic path.
- **Jail rosters are near the online ceiling.** 56 registered sources, 25
  counties with rows, and 28 actively delivering. The 22 switched-off counties
  are mostly no-roster, maintenance-mode, or WAF/Cloudflare cases; parsing code
  alone will not move that number.
- **Warrants are concentrated.** 6,664 rows across only six counties, led by
  Lewis and Clark and Flathead. Expanding warrants means new county sources or
  a state-wide warrant query, not another scrape of the same six.
- **Court events are the weakest court dataset.** 3,136 filings and 151 cases
  exist, but only 15 events. The court portal/maintenance issue is the blocker;
  filings can still support a filing-index page while events catch up.
- **Missing persons and sex-offender data are broad** (365 and 6,890 rows) and
  are already public; the remaining gap is coverage for agencies that do not
  publish, not parsing.

## Public-facing coverage page

`/county-coverage` now shows all-time counts per county for blotter records,
MHP crash incidents, jail bookings, and warrants, alongside the existing active
/ partial / configured / not-covered status. It is built from the live database
and is safe for anonymous visitors.

## Agency records requests filed 2026-12-26

A pilot request for public call-for-service / dispatch metadata covering
2026-01-01 through 2026-12-15 was prepared for the three largest coverage gaps.

- **Helena Police Department** — emailed `SSD@helenamt.gov` on 2026-12-26.
  Requests CFS reports with redactions, structured export if available, and a
  cost/volume estimate if not. Follow-up due 2027-01-09 (3–6 week batch window).
- **City of Kalispell** — emailed `cityclerk@kalispell.com` on 2026-12-26.
  Asks for public police-generated administrative/CFS records and notes the
  city's stated limitation that arrest records cannot be requested through the
  normal form. Follow-up due 2027-01-09; formal NextRequest submission may still
  be required.
- **Great Falls** — the JustFOIA portal requires requester credentials, so the
  request is staged in `docs/foia-2026-12-26/great-falls-cfs-request.md` for
  submission through the City's portal or City Attorney document form. It asks
  only for the public CFS command/dispatch log, not full case reports.

The request set and status are in `docs/foia-2026-12-26/tracking.csv`.

## Recommended next actions

1. **Add a daily Billings catch-up job** (`--days-back 14`) and monitor the
   2026-12-15 feed lag. This is the highest-value reliability fix.
2. **Follow up on the filed Helena/Kalispell requests** and submit the staged
   Great Falls request through JustFOIA/City Attorney form. If records arrive,
   ingest them through the existing blotter/county pipeline and update
   `docs/data-coverage-2026-12-26.md` with delivery dates and counts.
3. **Expand jail roster delivery** through the existing outreach/FOIA path for
   the 22 switched-off counties, prioritizing the 20 reachable-but-empty sites.
4. **Fix the court event portal** or add a filing-only court index; filings are
   already present, events are not.
5. **Re-run the CrimeMapping scout** if the endpoint recovers; it would add
   Great Falls/Carbon/Chouteau coverage through the existing parser.