# Montana Crime Database

`/crime-database` is a curated, source-separated view of the blotter and MHP CAD
data already in `blotter.db`. It does not merge records into a single incident
count and it does not expose raw narratives, descriptions, or officer names.

## Data sources

| Dataset | Table(s) | Source | Coverage in this snapshot |
|---|---|---|---|
| Blotter records | `records`, `blotters` | County blotter PDFs and calls-for-service feeds | Recent ingestion window; only counties with active feeds |
| MHP crash incidents | `crash_incidents` | Montana Highway Patrol CAD historical feed | 56 counties, November–December 2026 |
| Historical MTIBRS/FBI CDE | `crime_stats_agency_month`, `crime_stats_county_year` | FBI Crime Data Explorer / MTIBRS-NIBRS | 2016–2025, 56 counties; separate `/crime-trends` page |

The blotter and crash tables are deliberately kept separate in the page, API,
and CSV exports. A blotter record and a CAD event are different reporting
systems; summing them would create a false “total incidents” number.

## Privacy and safe fields

The public page and `/api/crime-database/incidents` expose only metadata:

- blotter records: `date`, `time`, `county`, `incident_type`, `agency_name`
- crash incidents: `occurred_at`, `county`, `incident_type`, `severity`,
  `highway`, `mile_marker`, `nearest_city`

They do **not** expose `records.details`, `records.officer`,
`crash_incidents.description`, `crash_incidents.raw_html`, or any other free-text
field. The county CSV and incident CSV use the same safe field set.

The `/crime-database/export.csv?format=incidents` endpoint is capped at the most
recent 5,000 rows for performance. It is still safe-field-only.

## API

All endpoints are anonymous with a per-IP daily quota (1,000 requests by default).

- `GET /api/crime-database/overview` — totals, dataset coverage, monthly series,
  county rows, severity counts, charge categories, quality checks, and recent
  safe records/crashes.
- `GET /api/crime-database/counties` — county rows with `records`, `crashes`,
  `total`, `population_2020`, `population_2024`, `records_per_100k`, and
  `crashes_per_100k`.
- `GET /api/crime-database/monthly` — `month`, `records`, `crashes`.
- `GET /api/crime-database/incidents?source=records|crashes&county=...&limit=...&offset=...`
  — paginated safe metadata; `limit` is capped at 200.
- `GET /api/crime-database/export.csv?format=counties|monthly|incidents`
  — CSV attachment. The county CSV includes population and per-100k columns.

Example:

```bash
curl -s 'https://mtblotter.com/api/crime-database/overview' | jq '.totals'
curl -s 'https://mtblotter.com/api/crime-database/incidents?source=crashes&limit=5' | jq '.rows[0]'
```

## Data quality

The page reports:

- blotter records with no `charge_category` (currently most rows);
- distinct CFS numbers used by more than one record;
- MHP rows missing coordinates (currently none);
- MHP rows with unknown severity (currently a large share of CAD complaints);
- whether `injuries`/`fatalities` are populated (currently they are not).

The MHP feed uses `severity` as its injury/fatality signal. Do not infer counts
from severity. A zero in a county-year or a missing county is not evidence of
zero crime; it can mean no reporting or a feed gap.

## Population and crude rates

`county_population` holds 2020 base and 2024 estimate populations for all 56
Montana counties, seeded from `data/county_population_mt.csv` (Census
CO-EST2024). `/crime-database` and the county API use these for crude
records-per-100k and crashes-per-100k values.

The rates are descriptive, not age-adjusted crime rates. Records rates are
only meaningful for the five counties with active blotter feeds; for the other
51, zero records means no ingestion, not zero incidents. Crash rates cover the
56 counties in the MHP CAD snapshot. The `LEWIS & CLARK` source spelling is
normalized to `LEWIS AND CLARK` in aggregates and API responses.

## Historical MTIBRS

`/crime-trends` covers the FBI CDE/MTIBRS agency-month and county-year series
from 2016–2025, including clearance rates and agency coverage. That page is the
place for historical county/agency comparisons. It is intentionally separate
from the recent blotter/CAD snapshot.

## Refresh and tests

The page is dynamic: no cache table is required. Ingestion cron jobs update the
underlying `records` and `crash_incidents` tables; the next request reflects the
new rows.

Run:

```bash
MB_REQUIRE_SIGNIN=false venv/bin/python -m pytest tests/test_crime_database.py -q
```

The tests cover page rendering, safe-field-only API responses, county filters,
CSV exports, the sign-in exemption, the unclassified charge category, and the
static sitemap entry.