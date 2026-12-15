---
name: record-normalization
description: Use when normalizing charges, bookings, agency/county names, or case records; fixing duplicates; or making schema/crosswalk changes.
---

# Record normalization

Make records consistent and faithful to the source. Preserve distinctions; do not let normalization turn a real difference into a duplicate or a fake one.

## Use when
- Charges, bond amounts, ages, dates, county/agency names, or booking fields look wrong.
- Duplicate records appear, or a crosswalk/schema change is needed.
- Case-lifecycle or arrest-to-disposition matching is in scope.

## Steps
1. **Scope the data.**
   - Identify the tables/fields (`records`, `blotters`, court/case tables) and read `services/normalization/` (`crosswalk.py`, `normalize.py`, `schema.py`, `text.py`).
   - Sample 20 raw and normalized rows; write down the source field, canonical field, and rule.

2. **Use the existing pipeline.**
   - Normalize through `services/normalization`; use the MTIBRS/MCA crosswalk version in `crosswalk.py`.
   - Normalize agency identity with `core/agency_normalization.py`; use `_slugify()` for county/agency keys.
   - Keep source values in the raw/source columns where the schema has them; do not overwrite evidence.

3. **Dedupe and match conservatively.**
   - Dedupe by entity + date + charge/booking, not name alone.
   - Use word-boundary matching for charges/keywords; avoid substring false positives.
   - For case lifecycle/arrest-to-disposition, require enough evidence; leave ambiguous rows unmatched and log them.

4. **Schema changes carefully.**
   - Prefer idempotent migrations in `schema.py`; back up the DB before any migration.
   - Test fresh init and an existing migrated DB; check indexes/constraints and old rows.
   - No manual `ALTER`/`UPDATE`/`DELETE` on production outside the normal pipeline without approval.

5. **Test and verify.**
   - Unit tests for the mapping/edge cases; an integration test with a small fixture if the change touches writes.
   - Run scoped tests; check counts and a sample of before/after rows.
   - Run `git diff --check`; confirm no unrelated changes are included.

## Output format
- Scope and tables/fields touched
- Mapping table: source -> canonical -> rule
- 2-3 before/after examples
- Test commands and results (scoped vs full, pre-existing failures noted)
- Risks, rollback, and approval needed

## Example of a good result
"Normalized 412 Billings rows: MCA statute mapped through crosswalk v2026.2, bond amounts parsed to numeric, 6 duplicates removed by entity+date+charge. Tests: 18 passed. Full suite: 2 pre-existing failures unrelated. No production write."

## Common mistakes
- Normalizing away meaningful distinctions (e.g. different counties/agencies with the same name).
- Deduping on name or fuzzy string alone.
- Silently dropping rows that fail mapping; log them for review.
- Hardcoding the MTIBRS version or county lists.
- Migrating production by hand or skipping the migrated-DB test.