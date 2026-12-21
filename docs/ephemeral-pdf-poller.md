# Ephemeral PDF Polling & Extraction

Small counties and municipal depots publish daily/weekly PDFs to WordPress media
libraries or DocumentCenter portals and then remove them after a short window
(Whitefish's police logs disappear after one week). This poller watches those
sources on a schedule, downloads new PDFs before they expire, and extracts
structured records through the normal Montana Blotter ingestion paths.

## Sources

| Key | Source | Discovery | Retention hint | Candidates | Extractor | Sync policy |
| --- | --- | --- | --- | --- | --- | --- |
| `roosevelt` | Roosevelt County jail roster | WordPress REST `/wp-json/wp/v2/media?search=CURRENT-INMATES-CHARGES` | 30 days | 10 | Coordinate table parser | Newest PDF only; older PDFs archived |
| `whitefish` | Whitefish PD calls-for-service logs | DocumentCenter blotter page | 7 days | 12 | Existing blotter parser | Every log is a separate incident feed |

Roosevelt PDFs are snapshots of the current inmate population. Syncing every
snapshot in sequence would mark people in the newest roster as released when
an older snapshot is processed, so the poller syncs only the newest PDF and
stores the older ones in the ledger with status `archived`.

## Pipeline

1. **Discover** — query the WordPress media API (newest first) or parse the
   DocumentCenter anchors. Labels like `12-10-LOG` are parsed as dates; a
   doc-id fallback is only used when no date is present.
2. **Validator check** — `HEAD` the URL and compare `ETag` / `Last-Modified`
   with the ledger. A match with a stored local file is skipped without
   downloading.
3. **Hash fallback** — if validators are missing/changed, download and compare
   SHA-256. Identical bytes are skipped even if the portal changed its ETag.
4. **Ledger** — upsert `ephemeral_artifacts` with `first_seen_at`,
   `last_seen_at`, `expires_at` (last seen + retention), size, page count,
   record count, status, and error.
5. **Extract** — Roosevelt: pdfplumber word coordinates using mugshot images as
   row anchors and column x-boundaries. If the text layer is missing or yields
   less than 80% of the PDF's printed total, the same parser retries with
   Tesseract OCR (300 DPI render, TSV word boxes, name band narrowed to
   x<245 to avoid mugshot artifacts); this is a slow path (~5-6s/page) and is
   used only when needed. Whitefish: the existing BlotterParser via
   `process_new_blotter`.
6. **Ingest** — Roosevelt rows map to `jail_bookings` through `_sync_records`
   (upsert by person name, mark absent people released). Whitefish PDFs become
   blotters/records through the standard pipeline.

A parse guard refuses to sync a roster that yields zero rows or less than 80%
of the PDF's printed `Total Records`, preventing a layout change from marking
the whole jail population released. If the coordinate parser finds nothing,
`fetch_roosevelt_bookings` falls back to the legacy line parser.

## Ledger

`ephemeral_artifacts` (one row per source URL + content version):

| Column | Purpose |
| --- | --- |
| `source_key`, `source_url` | Identity / unique source |
| `content_sha256` | Content hash; unchanged downloads are skipped |
| `etag`, `last_modified` | Validator cache for cheap HEAD checks |
| `storage_path`, `bytes`, `pdf_pages` | Local archive and basic metadata |
| `record_count` | Parsed inmates/records (rosters) |
| `first_seen_at`, `last_seen_at`, `expires_at` | Retention audit |
| `status` | `synced`, `published`, `duplicate`, `archived`, `failed` |
| `last_error` | Failure detail |

`failed` rows are excluded from the validator shortcut, so the next run retries
them even if the ETag is unchanged.

## Scheduling

`crontab.txt` and the live crontab include:

```cron
25 6 * * * /usr/bin/nice -n 19 /opt/montanablotter/venv/bin/python /opt/montanablotter/job_runner.py --name ephemeral_pdf_poller --log /opt/montanablotter/logs/ephemeral_pdf_poller.log --workdir /opt/montanablotter -- /opt/montanablotter/venv/bin/python -m services.ingestion.ephemeral_poller --source all
```

The existing Whitefish job every 25 minutes remains as a faster safety net; the
daily poller adds hash-based skipping, archival, and the Roosevelt roster.

## Manual commands

```bash
cd /opt/montanablotter

# Dry run: download/parse, write nothing
/opt/montanablotter/venv/bin/python -m services.ingestion.ephemeral_poller --source all --dry-run

# Poll both sources and ingest new PDFs
/opt/montanablotter/venv/bin/python -m services.ingestion.ephemeral_poller --source all

# List artifacts past their retention window
/opt/montanablotter/venv/bin/python -m services.ingestion.ephemeral_poller --source all --report-expired
```

Use `job_runner.py` (as the cron entry does) when running under the normal
worker/lock environment.

## Verification

```sql
-- Ledger health
SELECT status, COUNT(*) FROM ephemeral_artifacts GROUP BY status;

-- Latest synced Roosevelt roster
SELECT filename, record_count, last_seen_at, expires_at
FROM ephemeral_artifacts
WHERE source_key='roosevelt-roster' AND status='synced';

-- Roosevelt rows now carrying age and parsed charges
SELECT COUNT(*) FROM jail_bookings
WHERE county_slug='roosevelt' AND is_current=1 AND age IS NOT NULL;

-- Failed attempts worth retrying
SELECT source_key, filename, last_error, last_seen_at
FROM ephemeral_artifacts WHERE status='failed';
```

On 2026-12-12 the poller parsed the 11-30-2026 Roosevelt roster as 48/48 rows
and synced 47 updates + 1 new record, with all 48 current rows carrying ages.

## Files

- `services/ingestion/ephemeral_poller.py` — poller, ledger, CLI.
- `services/ingestion/extractors/roosevelt_roster.py` — coordinate table parser.
- `services/ingestion/fetchers/public_roster_inmate.py` — prefers the new parser,
  falls back to the legacy text parser.
- `tests/test_roosevelt_roster_parser.py`, `tests/test_ephemeral_poller.py`.

## Rollback

The production DB was backed up to
`backups/blotter.db.pre-ephemeral-20261212` before the first live run. To undo:
stop the cron entry, restore that backup over `blotter.db`, and remove the
`ephemeral_artifacts` table (or restore the backup). Downloaded PDFs under
`uploads/roosevelt-roster/` and `uploads/whitefish-blotter/` are additive.