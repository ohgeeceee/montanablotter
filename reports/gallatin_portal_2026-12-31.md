# Gallatin CentralSquare portal ingest — run report

Generated: 2026-12-31 02:21 UTC

## Ingestion (live DB)

- Source: https://portal-mt-gallatin-so.centralsquarecloudgov.com/reports and /api/portal/warrants/load
- Reports archived: 11 PDFs (sha256-deduped in `source_documents`, ledger in `portal_reports`)
- Calls-for-service parsed: 2 PDFs → 335 records (GCSO 151 dated 2026-12-29, Bozeman 184 dated 2026-12-30) in blotters 241/242
- Warrants upserted: 2,990 fetched (2,958 new, 32 updated, 0 resolved) under `source_slug=gallatin-cs`
- Cron: `17 3 */3 * *` via `scripts/ops/run_gallatin_portal.sh`, log `logs/gallatin_portal.log`
- Re-run check: second run fetched 2,990 warrants, 0 new reports; exit 0

## Montana county coverage (current rows in DB)

- Both jail roster + active warrants: **6** — Flathead, Gallatin, Jefferson, Lewis and Clark, Ravalli, Rosebud
- Jail roster only: **19** — Beaverhead, Cascade, Chouteau, Custer, Dawson, Deer Lodge, Fallon, Fergus, Glacier, Hill, Lake, Lincoln, Missoula, Park, Roosevelt, Silver Bow, Valley, Wheatland, Yellowstone
- Active warrants only: **1** — Sheridan
- Neither in DB: **30** — Big Horn, Blaine, Broadwater, Carbon, Carter, Daniels, Garfield, Golden Valley, Granite, Judith Basin, Liberty, Madison, McCone, Meagher, Mineral, Musselshell, Petroleum, Phillips, Pondera, Powder River, Powell, Prairie, Richland, Sanders, Stillwater, Sweet Grass, Teton, Toole, Treasure, Wibaux

## Portal probe (128 host variants across 56 counties)

Live CentralSquare/Zuercher portals found: Gallatin (CentralSquare, warrants+reports+inmates), Jefferson (Zuercher, inmates only), Ravalli (Zuercher, inmates only). Roosevelt/Valley/Wheatland Zuercher hosts return 500/404.

## Notes / limits

- "Neither" means no current jail roster and no active warrant list in mtblotter; it does not mean the county has no public data. Several have blotters/incident feeds from other sources.
- 30 counties have no machine-readable feed in the DB; the normal path is a public-records request, not a scraper. Wrong-state sources are configured for Carter, Garfield, Phillips and Prairie and should be removed.
- No commit/push was made: the working tree contains other workstreams' uncommitted edits, and a push would trigger an auto-deploy that ships those too.
