# Montana county jail coverage — verified 2026-12-31

Source of truth: `jail_booking_sources` joined to `jail_bookings` in `blotter.db`.

**24 of 56 counties have people currently in custody.** 7 enabled sources are live but returning no rows today; 25 sources are disabled. 1 live source(s) have not refreshed since midnight UTC.

A county counts as covered only when a fetch produced validated rows. A page that answers 200 and yields zero rows is reported as empty, not as coverage.

## Counties with people in custody

| County | Current | Last success | Source |
|---|---:|---|---|
| Yellowstone | 603 | 2026-12-31 02:16:00 | enabled |
| Missoula | 324 | 2026-12-31 01:38:01 | enabled |
| Cascade | 289 | 2026-12-31 02:16:00 | enabled |
| Lewis and Clark | 145 | 2026-12-31 02:16:00 | enabled |
| Gallatin | 131 | 2026-12-31 02:16:00 | enabled |
| Flathead | 110 | 2026-12-31 02:16:00 | enabled |
| Silver Bow | 110 | 2026-12-31 02:43:40 | enabled |
| Ravalli | 54 | 2026-12-31 02:16:00 | enabled |
| Roosevelt | 51 | 2026-12-31 02:16:00 | enabled |
| Lake | 34 | 2026-12-31 02:41:36 | enabled |
| Fergus | 30 | 2026-12-31 02:16:00 | enabled |
| Lincoln | 27 | 2026-12-31 02:16:00 | enabled |
| Glacier | 19 | 2026-12-31 02:16:00 | enabled |
| Valley | 19 | 2026-12-31 02:16:00 | enabled |
| Dawson | 18 | 2026-12-31 02:16:00 | enabled |
| Park | 17 | 2026-12-30 15:10:00 | enabled |
| Jefferson | 16 | 2026-12-31 02:16:00 | enabled |
| Chouteau | 14 | 2026-12-31 02:16:00 | enabled |
| Beaverhead | 13 | 2026-12-31 02:16:00 | enabled |
| Custer | 11 | 2026-12-31 02:16:00 | enabled |
| Deer Lodge | 11 | 2026-12-31 02:16:00 | enabled |
| Rosebud | 8 | 2026-12-31 02:16:00 | enabled |
| Wheatland | 7 | 2026-12-31 02:16:00 | enabled |
| Fallon | 4 | 2026-12-31 02:16:00 | enabled |

## Enabled but not producing rows today

| County | Current | Last success | Blocker / note |
|---|---:|---|---|
| Big Horn | 0 | None | Big Horn County CitizenRIMS has public inmate access disabled by the agency. |
| Broadwater | 0 | None | Site times out from ingest machine (TCP connect to 34.94.199.155:443 fails; both HTTP and HTTPS). Parser ready — re-enable when network path recovers. |
| Carbon | 0 | None | Zuercher API endpoint not found for https://carbon-so-mt.zuercherportal.com (portal may not expose public API). |
| Mineral | 0 | 2026-12-31 02:16:00 | — |
| Pondera | 0 | 2026-12-31 02:16:00 | — |
| Powell | 0 | 2026-12-31 02:16:00 | — |
| Sanders | 0 | None | Sanders roster temporarily unavailable: 404 Client Error: Not Found for url: https://www.sanderscounty.gov/common/modules/debug/404.aspx?404;https://co.sanders.mt.us:443/212/Sheriffs-Office/jms_public/functions/search.php |
| Park | 17 | 2026-12-30 15:10:00 | STALE: Parsed zero jail booking rows for Park with 17 current booking(s); refusing to mark releases. |

## Disabled sources

| County | Current | Blocker / note |
|---|---:|---|
| Blaine | 0 | HTTPSConnectionPool(host='www.blainecountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnection(host='www.blainecountymt.gov', port=443): Failed to resolve 'www.blainecountymt.gov' ([Errno -5] No address associated with hostname)")) Verified 2026 |
| Carter | 0 | Wrong-state source carter: cartercountysheriff.us is Carter County, OKLAHOMA (Ardmore, OK 73401), not Carter County, Montana (Ekalaka). |
| Daniels | 0 | Verified 2026-12-29: danielscountymt.gov/sheriff is a department landing page with no roster link/PDF. No online roster. |
| Garfield | 0 | Wrong-state source garfield: garcosheriff.com is Garfield County, COLORADO (Glenwood Springs, CO 81601), not Garfield County, Montana (Jordan). Montana has no county jail and no online roster. |
| Golden Valley | 0 | HTTPSConnectionPool(host='www.goldenvalleymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnection(host='www.goldenvalleymt.gov', port=443): Failed to resolve 'www.goldenvalleymt.gov' ([Errno -2] Name or service not known)")) Verified 2026-12-29: go |
| Granite | 0 | No online roster: sheriff page lists forms only, no roster link/PDF; adapter not implemented Verified 2026-12-31: granitecountymt.gov/598/Sheriff-Coroners-Office has no inmate/roster content. Disabled rather than run as a permanent no-op. |
| Hill | 33 | — |
| Judith Basin | 0 | HTTPSConnectionPool(host='www.judithbasincountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnection(host='www.judithbasincountymt.gov', port=443): Failed to resolve 'www.judithbasincountymt.gov' ([Errno -5] No address associated with hostname)") |
| Liberty | 0 | Verified 2026-12-29: libertycountymt.gov/sheriff is a Wix department page with no roster link/PDF. No online roster. |
| Madison | 0 | madison-so-mt.zuercherportal.com does not exist (all /api/portal paths 404). No roster published. Verified 2026-12-29: madison-so-mt.zuercherportal.com does not exist (all /api/portal paths 404); no roster published. |
| McCone | 0 | Verified 2026-12-29: mcconecountymt.gov/departments/sheriff-coroner is a department page with no roster link/PDF. No online roster. |
| Meagher | 0 | meagher-so-mt.zuercherportal.com does not exist (all /api/portal paths 404). No roster published. Verified 2026-12-29: meagher-so-mt.zuercherportal.com does not exist (404 on all /api/portal paths); no roster published. |
| Musselshell | 0 | HTTPSConnectionPool(host='www.musselshellcountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnection(host='www.musselshellcountymt.gov', port=443): Failed to resolve 'www.musselshellcountymt.gov' ([Errno -5] No address associated with hostname)") |
| Petroleum | 0 | HTTPSConnectionPool(host='www.petroleumcountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnection(host='www.petroleumcountymt.gov', port=443): Failed to resolve 'www.petroleumcountymt.gov' ([Errno -5] No address associated with hostname)")) Veri |
| Phillips | 0 | Blocked wrong-state source slug 'phillips'; expected domain phillipscosheriff.com. |
| Powder River | 0 | 404 Client Error: Not Found for url: https://www.powderrivercounty.org/sheriff Verified 2026-12-29: prco.mt.gov/Sheriff-Office links only CIDNET video calls and permit forms; no roster. No online roster. |
| Prairie | 0 | Wrong-state source prairie: myr2m.com/PrairieCoRoster is Prairie County, ARKANSAS (De Valls Bluff, AR 72526), not Prairie County, Montana (Terry). |
| Richland | 0 | HTTPSConnectionPool(host='www.richlandcountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnection(host='www.richlandcountymt.gov', port=443): Failed to resolve 'www.richlandcountymt.gov' ([Errno -5] No address associated with hostname)")) Verifie |
| Sheridan | 0 | Verified 2026-12-29: sheridancountymt.gov/sheriff is a department page with no roster link/PDF. No online roster. |
| Stillwater | 0 | stillwater-so-mt.zuercherportal.com does not exist (all /api/portal paths 404). Arrestees are housed at Yellowstone County. Verified 2026-12-29: stillwater-so-mt.zuercherportal.com does not exist (404); arrestees housed at Yellowstone County per prior note. No online roster. |
| Sweet Grass | 0 | HTTPSConnectionPool(host='www.sweetgrasscountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnection(host='www.sweetgrasscountymt.gov', port=443): Failed to resolve 'www.sweetgrasscountymt.gov' ([Errno -5] No address associated with hostname)")) V |
| Teton | 0 | Verified 2026-12-29: tetoncountymt.gov/sheriff is a department page with no roster link/PDF. No online roster. |
| Toole | 0 | Verified 2026-12-29: toolecountymt.gov/sheriffs-office/ is a department page with no roster link/PDF. No online roster. |
| Treasure | 0 | Verified 2026-12-29: treasurecountymt.gov/tcsheriff is a department page with no roster link/PDF. No online roster. |
| Wibaux | 0 | HTTPSConnectionPool(host='www.wibauxcountymt.gov', port=443): Max retries exceeded with url: /sheriff (Caused by NameResolutionError("HTTPSConnection(host='www.wibauxcountymt.gov', port=443): Failed to resolve 'www.wibauxcountymt.gov' ([Errno -5] No address associated with hostname)")) Verified 2026 |

## Notes

- **Hill** is email-fed: the daily DOCX roster arrives at support@mtblotter.com and is ingested by `email_worker`/`havre_inmate`, so it is intentionally absent from the hourly web sweep.
- **Park** now points at `parkcountymt.gov/.../Inmates-Housed/` (the old `parkcounty.org` URL returned 403). The page has an Inmate Roster table but the current parser returns zero rows, so Park is held at 17 rows and refuses to infer releases rather than guess.
- **Granite** was disabled on 2026-12-31: the sheriff page contains forms only, with no roster link or PDF, and no adapter exists. Running it would be a permanent no-op.
- **Wrong-state blocks** (Carter, Garfield, Phillips, Prairie) are other-state sources and must not be mixed into Montana coverage; Montana counterparts were re-checked and publish no roster.
- **Police blotters / incident feeds** are a separate dataset from jail bookings. City feeds (Billings, Missoula, Bozeman, Whitefish) are ingested by their own fetchers; a county-level police-blotter sweep has not been completed and is the next gap to check.

## Repeatable method

```bash
# probe every registered + candidate URL (status, PDF/HTML, name hits)
venv/bin/python3 scripts/ops/probe_all_roster_sources.py --workers 8
# refresh one county and show the diff
MB_DB_PATH=/opt/montanablotter/blotter.db ./venv/bin/python3 services/ingestion/jail_bookings.py --county <slug>
```

_Generated 2026-12-31 from `blotter.db`._