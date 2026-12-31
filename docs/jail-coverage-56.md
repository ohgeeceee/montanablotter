# Montana county jail coverage — verified 2026-12-11

Source of truth: `jail_booking_sources` joined to `jail_bookings` in blotter.db.
**24 of 56 counties** return booking rows; 1900 people are currently in custody in the database.

A county counts as covered only when a fetch produced validated rows. A source page that
answers HTTP 200 and yields zero rows is reported as dark here, not as coverage.

## Counties with data

| County | Total rows | Current | Last seen | Source |
|---|---|---|---|---|
| Beaverhead | 20 | 12 | 2026-12-11 08:20 | HTML/portal |
| Cascade | 486 | 239 | 2026-12-11 06:16 | HTML/portal |
| Chouteau | 14 | 14 | 2026-12-11 08:20 | HTML/portal |
| Custer | 31 | 10 | 2026-12-11 08:20 | HTML/portal |
| Dawson | 33 | 21 | 2026-12-11 08:20 | HTML/portal |
| Deer Lodge | 14 | 14 | 2026-12-11 08:50 | HTML/portal |
| Fallon | 8 | 7 | 2026-12-11 08:20 | HTML/portal |
| Fergus | 48 | 31 | 2026-12-11 08:20 | HTML/portal |
| Flathead | 262 | 110 | 2026-12-11 08:20 | HTML/portal |
| Glacier | 32 | 14 | 2026-12-11 08:20 | HTML/portal |
| Hill | 77 | 38 | 2026-12-10 21:17 | HTML/portal |
| Jefferson | 66 | 18 | 2026-12-11 08:20 | HTML/portal |
| Lake | 85 | 31 | 2026-12-11 08:20 | PDF |
| Lewis and Clark | 285 | 144 | 2026-12-11 08:20 | PDF |
| Lincoln | 28 | 28 | 2026-12-11 08:49 | CentralSquare API |
| Missoula | 662 | 306 | 2026-12-10 19:20 | HTML/portal |
| Park | 57 | 12 | 2026-12-11 08:20 | HTML/portal |
| Ravalli | 335 | 59 | 2026-12-11 08:20 | HTML/portal |
| Roosevelt | 65 | 47 | 2026-12-11 08:20 | HTML/portal |
| Rosebud | 11 | 11 | 2026-12-11 08:49 | HTML/portal |
| Silver Bow | 385 | 69 | 2026-12-11 08:20 | HTML/portal |
| Valley | 29 | 19 | 2026-12-11 08:20 | HTML/portal |
| Wheatland | 7 | 7 | 2026-12-11 08:52 | HTML/portal |
| Yellowstone | 1898 | 639 | 2026-12-11 08:20 | HTML/portal |

## Dark counties and why

| County | Enabled | Blocker |
|---|---|---|
| Big Horn | yes | Big Horn County CitizenRIMS has public inmate access disabled by the agency. |
| Blaine | no | HTTPSConnectionPool(host='www.blainecountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnecti... |
| Broadwater | yes | Site times out from ingest machine (TCP connect to 34.94.199.155:443 fails; both HTTP and HTTPS). Parser ready — re-enable when network path recovers. |
| Carbon | no | carbon-so-mt.zuercherportal.com does not exist (all /api/portal paths 404). carbonmt.gov publishes no roster; carboncountysheriff.com is a Pennsylv... |
| Carter | no | DISABLED: wrong-state source. cartercountysheriff.us = Carter County, OKLAHOMA (Ardmore, OK) |
| Daniels | no | Fetched 0 records from Daniels. |
| Gallatin | yes | Live CentralSquare portal (portal-mt-gallatin-so.centralsquarecloudgov.com); 131 records ingested 2026-12-31, refreshed hourly. |
| Garfield | no | DISABLED: wrong-state source. garcosheriff.com = Garfield County, COLORADO (Glenwood Springs, CO) |
| Golden Valley | no | HTTPSConnectionPool(host='www.goldenvalleymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnecti... |
| Granite | yes | Fetched 0 records from Granite. |
| Judith Basin | no | HTTPSConnectionPool(host='www.judithbasincountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSCon... |
| Liberty | no | Fetched 0 records from Liberty. |
| Madison | no | madison-so-mt.zuercherportal.com does not exist (all /api/portal paths 404). No roster published. |
| McCone | no | Fetched 0 records from McCone. |
| Meagher | no | meagher-so-mt.zuercherportal.com does not exist (all /api/portal paths 404). No roster published. |
| Mineral | yes | Fetched 0 records from Mineral. |
| Musselshell | no | HTTPSConnectionPool(host='www.musselshellcountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSCon... |
| Petroleum | no | HTTPSConnectionPool(host='www.petroleumcountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConne... |
| Phillips | yes | Fetched 0 records from Phillips. |
| Pondera | yes | Fetched 0 records from Pondera. |
| Powder River | no | 404 Client Error: Not Found for url: https://www.powderrivercounty.org/sheriff |
| Powell | yes | Fetched 0 records from Powell. |
| Prairie | no | DISABLED: wrong-state source. myr2m.com/PrairieCoRoster = Prairie County, ARKANSAS (De Valls Bluff) |
| Richland | no | HTTPSConnectionPool(host='www.richlandcountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnec... |
| Sanders | yes | Sanders roster temporarily unavailable: 404 Client Error: Not Found for url: https://www.sanderscounty.gov/common/modules/debug/404.aspx?404;https:... |
| Sheridan | no | Fetched 0 records from Sheridan. |
| Stillwater | no | stillwater-so-mt.zuercherportal.com does not exist (all /api/portal paths 404). Arrestees are housed at Yellowstone County. |
| Sweet Grass | no | HTTPSConnectionPool(host='www.sweetgrasscountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConn... |
| Teton | no | Fetched 0 records from Teton. |
| Toole | no | Fetched 1 records from Toole. |
| Treasure | no | Fetched 0 records from Treasure. |
| Wibaux | no | HTTPSConnectionPool(host='www.wibauxcountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnecti... |

## Repeatable method

```
# 1. probe every registered + manifest candidate URL (status, PDF/HTML, name hits)
venv/bin/python3 scripts/ops/probe_all_roster_sources.py --workers 8

# 2. probe a CentralSquare / Zuercher portal directly
venv/bin/python3 scripts/ops/cs_portal_probe.py --portal portal-mt-lincoln-so --raw

# 3. run one county and check the DB, never the job summary
venv/bin/python3 services/ingestion/jail_bookings.py --county <slug>
```

## What actually unlocked counties in this pass

1. **Lincoln** — the sheriff's PDF was a 10-month-old snapshot. The live jail system is a
   CentralSquare portal (`portal-mt-lincoln-so.centralsquarecloud.com`). See
   `fetchers/central_square_inmate.py` for the API contract (in_custody is a DATE).
2. **Rosebud** — the registered Zuercher portal does not exist. The county publishes a dated
   `Incarceration-List-<MMDDYY>.pdf`; parse it with pdfplumber's `extract_tables`.
3. **Deer Lodge** — `DocumentCenter/View/248` is a stable id whose filename carries the publish
   date (`Jail-Roster-12102026-PDF`). Register the landing page, re-discover the link each run.
4. **Wheatland** — dated `Inmate-Roster-YYYY-MMDD.pdf` linked from the sheriff page. Note the
   document says both 'Booking Date' and 'Bonding Date' in the same file.
5. **Routing trap** — `ZUERCHER_COUNTIES` is checked before the per-county branches, so a county
   left in that set silently goes to a 404 fetch even when it has a working adapter.

## Remaining path to 56

- **Regional jails (no jail of their own):** Blaine, Judith Basin, Phillips, Stillwater, Treasure,
  Powder River. Their arrestees appear in Chouteau/Lincoln, Fergus, Valley, Yellowstone and Rosebud
  rosters respectively. Publish them as 'housed at X' links rather than duplicating people into a
  county that never booked them.
- **Agency-side blocks:** Big Horn (CitizenRIMS inmate access disabled by the agency), Broadwater (host unreachable from this network).
- **No public roster:** Daniels, Golden Valley, Granite, Liberty, McCone, Mineral, Musselshell,
  Petroleum, Pondera, Richland, Sheridan, Sweet Grass, Teton, Toole, Wibaux, Sanders, Powell.
  These need records requests — the state has no statute requiring online posting.
- **Trap to avoid:** `ponderacountyjail.org`, `granitecountyjail.org`, `carboncountysheriff.com` and
  `phillipscosheriff.com` are lead-gen sites for other states (Carbon = Pennsylvania) or third-party
  aggregators. Never wire them as a county source.

## 2026-12-29 status addendum

Re-verified all 56 registry rows against the live sites and re-enabled the counties that
actually publish a roster. The registry (`COUNTY_DIRECTORY` in `app.py`) and
`jail_booking_sources` were updated together — the app sync nulls/disables any county the
directory marks as having no online roster, so one without the other gets reverted.

**Re-enabled and verified live (rows written, fetchers run):**

- **Lincoln** — CentralSquare portal `/api/portal/inmates/init` + `/load`; 29 in-custody records
  (6 new). The old entry pointed at a months-old PDF.
- **Rosebud** — sheriff page links the dated `Incarceration-List-122826.pdf`; 9 records (3 new).
  The Zuercher portal in the old notes never existed.
- **Wheatland** — sheriff page links `Inmate-Roster-2026-1214.pdf`; 6 records (0 new, 6 updated —
  the PDF is a 12-14 snapshot, so treat this county as weekly until a newer file appears).

**Parser fix — Park:** the page is a CSS layout behind a Cloudflare challenge, so the old
table-only parser saw zero rows and refused to mark releases (18 current bookings stuck).
`roster_generic.fetch_park_bookings` now (a) tries the static table, (b) only falls back to
headless Chromium when the response is a challenge, and (c) parses the rendered text layout
(name, charge/bond lines, `AGENCY / MM-DD-YYYY`). Live ingest is still blocked at the moment:
the edge returns 403 to this IP, so the next hourly run is the live verification. Tests cover
the parser and the fallback trigger (`tests/test_park_rendered_parser.py`).

**Verified no online roster (notes updated, left disabled):** Blaine, Daniels, Golden Valley,
Judith Basin, Liberty, Madison, McCone, Meagher, Musselshell, Petroleum, Powder River, Richland,
Sheridan, Stillwater, Sweet Grass, Teton, Toole, Treasure, Wibaux. Their pages are department
/ forms pages or the Zuercher portals do not exist.

**Enabled but not fetching (notes updated):**

- **Big Horn** — agency disables public CitizenRIMS inmate access.
- **Missoula** — the roster refresh postback now gets a Cloudflare 403; only the default
  letter-A section is server-rendered. Needs a browser/session or alternate feed.
- **Sanders** — `sanders-mt.publiclogs.com` backend is down (`mysqli_connect: Connection
  refused`) and its TLS cert is expired.
- **Broadwater** — host unreachable from the ingest machine (TCP timeout to
  34.94.199.155:443); parser ready.
- **Carbon** — `carbonmt.gov/sheriff/` is a forms page; Zuercher has no API.
- **Gallatin** — resolved: CentralSquare portal live since 2026-12-31 (131 records), refreshed hourly.
