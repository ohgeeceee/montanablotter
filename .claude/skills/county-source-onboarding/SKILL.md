---
name: county-source-onboarding
description: Use when adding a new Montana county source (jail roster, blotter, crime/court feed) or wiring a new fetcher/parser into montanablotter.
---

# County source onboarding

Add one county source end to end, verify it against the live source, and leave the change reviewable. Do not deploy, commit, or change production data without explicit approval.

## Use when
- A county is missing or stale in coverage, or a new source/feed needs wiring.
- Adding a fetcher in `services/ingestion/fetchers/` or a parser under `services/ingestion/extractors/`.

## Steps
1. **Confirm the gap and pick the closest existing pattern.**
   - Check the county inventory and source registry for the county and source type.
   - Find the closest existing fetcher/parser (PDF table, HTML table, JSON API, portal). Read it before writing new code.
   - Record the source URL, publication cadence, timezone, and whether the page is dated.

2. **Check the source before coding.**
   - Fetch the live page/PDF yourself; save a sample to `/var/tmp` (not `/tmp`, which is a small tmpfs).
   - Confirm the date/format is stable and that a stale or partial page is detectable.
   - If the source needs login, a browser, or OCR, note it and reuse the existing pattern (`playwright_mt_inmate.py`, tesseract+poppler).

3. **Write the fetcher.**
   - Follow the nearest fetcher's structure: docstring with source URL and columns, session, parse function, CLI `main()`.
   - Return the project's normalized record model (e.g. `JailBookingRecord`), not raw HTML/PDF text.
   - Extract the publication date from the page/filename; refuse to ingest a missing or implausible date.
   - Reject section headers, nav text, and summary rows; require a name-shaped cell.
   - Log counts: fetched, parsed, accepted, rejected with reasons.

4. **Isolate parsing and test it.**
   - Put fragile parsing in a pure function (`parse_*`) that takes text/HTML/words/PDF data, not network I/O.
   - Add `tests/test_<county>_<source>.py` using a sanitized real fixture. Assert rows, key fields, and rejection of non-record rows.
   - For coordinate-based PDFs, test words/images, not extracted text order.

5. **Wire it in and verify.**
   - Register the county in the existing runner/job path (`jail_bookings.py --county`, cron, or the relevant job).
   - Run the fetcher in read-only/dry mode against the live source; compare a sample of rows to the page by eye.
   - Run the scoped test file, then `git diff --check`.
   - Check the source health/coverage path picks it up.

## Output format
Return:
- County/source, URL, cadence, format
- Files added/changed (with line refs)
- Fixture + test command and result
- Live verification: rows accepted/rejected, date used, any manual check
- Known limits and rollback (delete the new files / revert the commit)

## Example of a good result
"Added X County PDF ingestion: fetcher plus a parser test. Live check: 12 rows accepted, 0 rejected, dated 2026-12-09. Scoped tests pass. No deploy or commit."

## Common mistakes
- Trusting one page or one run; ignoring stale/partial snapshots.
- Assuming column order or that every row is an inmate.
- Hardcoding a county name or URL instead of deriving it from the source/config.
- Silently dropping rows to make counts look right.
- Writing an untestable function that does network I/O and parsing together.
- Committing or deploying while the working tree has unrelated changes.