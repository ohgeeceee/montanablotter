---
name: ingestion-debug
description: Use when a county feed, PDF, email intake, or scraper is missing, stale, duplicated, or misparsed, or an ingestion alert fired.
---

# Ingestion debug

Diagnose and fix one ingestion failure with a reproducible test. Read-only investigation first; no production writes, deploys, or restarts without approval.

## Use when
- A county's records are missing, older than expected, duplicated, or visibly wrong.
- An alert/source-health check fired, a job failed in `logs/`, or a PDF/HTML parse produced bad rows.

## Steps
1. **Pin the symptom.**
   - County/source, expected date/range, actual rows, when it last worked, and whether it affects all records or one field.
   - Check `logs/` for the job, the alert/source-health view, and the uploads/queue state. Query `blotter.db` read-only for counts by county/date.

2. **Reproduce outside production.**
   - Fetch the source to `/var/tmp`; run the parser/fetcher in isolation with a temp DB if needed.
   - Compare raw source rows to parsed rows: what arrived, what was dropped, what shifted.

3. **Classify before patching.**
   - Source down / format drift / stale or partial snapshot / duplicate / parser column shift / date mapping / PII or auth issue.
   - Confirm whether the fix belongs in the fetcher, the parser, or the pipeline (dedupe/date/state).

4. **Patch the smallest thing that works.**
   - Prefer a parser fix over scraping harder; add a guard for stale/partial data rather than silently accepting it.
   - Keep the original source file; log accepted/rejected counts and reasons.
   - Never delete PDFs/backups or write production DB rows outside the normal ingest pipeline.

5. **Prove it.**
   - Add/update a test with a sanitized real fixture; run scoped tests, then the full suite only if the change is broad.
   - Re-run the job in dry-run/retry after backup; verify counts and a manual sample against the source.
   - Check idempotency: running twice must not duplicate.

## Output format
- Symptom and evidence (logs, counts, sample)
- Root cause
- Diff/files changed
- Tests: before/after results (including any pre-existing failures)
- Live/dry-run verification numbers
- Rollback plan and anything needing approval

## Example of a good result
"Hill HCSO roster was stale: the source date was 4 days old but the job accepted it. Added a max-age guard and a test with an old fixture; scoped test passes; dry run now refuses and alerts. No deploy."

## Common mistakes
- Patching the scraper when the parser is wrong.
- Fixing counts by dropping rows or overriding dates.
- Assuming the site is correct because the fetch succeeded.
- Running only the full suite and ignoring the failing scoped test.
- Changing production data or restarting services to "see if it works".