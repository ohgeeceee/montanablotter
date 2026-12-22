#!/usr/bin/env python3
"""Backfill canonical date keys on ``records``.

The ``records.date`` column mixes ``YYYY-MM-DD``, ``MM/DD/YY`` and occasional
ambiguous values such as ``12/21/2``.  This script:

1. adds ``records.date_sort`` / ``records.date_parse_status`` if missing,
2. rewrites unambiguous dates to ISO ``YYYY-MM-DD`` and fills ``date_sort``,
3. flags ambiguous/invalid dates in ``date_parse_status`` while leaving the
   original text and ``date_sort`` NULL (never guessed),
4. never deletes or drops rows.

Dry-run by default; pass ``--apply`` to write.  Safe with SQLite WAL: use a
short busy timeout and commit per batch.  Take a backup first (e.g. the SQLite
backup API) before running with ``--apply`` on production.

Examples:
    python backfill_record_dates.py --db /path/to/blotter.db
    python backfill_record_dates.py --db /path/to/blotter.db --apply
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter
from typing import Iterable, List, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.record_dates import (  # noqa: E402
    STATUS_AMBIGUOUS,
    STATUS_EMPTY,
    STATUS_INVALID,
    STATUS_OK,
    parse_record_date,
)

UPDATE_SQL = (
    "UPDATE records SET date = ?, date_sort = ?, date_parse_status = ? WHERE id = ?"
)


def ensure_columns(conn: sqlite3.Connection) -> List[str]:
    """Add the date columns/index if absent. Returns added column names."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(records)")}
    added: List[str] = []
    if 'date_sort' not in existing:
        conn.execute("ALTER TABLE records ADD COLUMN date_sort TEXT")
        added.append('date_sort')
    if 'date_parse_status' not in existing:
        conn.execute(
            "ALTER TABLE records ADD COLUMN date_parse_status TEXT NOT NULL DEFAULT 'ok'"
        )
        added.append('date_parse_status')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_records_date_sort ON records(date_sort)')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_records_date_sort_status '
        'ON records(date_sort, date_parse_status)'
    )
    conn.commit()
    return added


def _chunked(rows: Iterable[Tuple], size: int) -> Iterable[List[Tuple]]:
    chunk: List[Tuple] = []
    for row in rows:
        chunk.append(row)
        if len(chunk) >= size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def backfill(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    batch_size: int = 500,
    verbose: bool = False,
) -> dict:
    """Normalize dates in place. Returns a stats dict (never deletes rows)."""
    ensure_columns(conn)
    rows = conn.execute(
        "SELECT id, date, date_sort, date_parse_status FROM records ORDER BY id"
    ).fetchall()

    final_status = Counter()
    updates: List[Tuple[str, str | None, str, int]] = []
    examples: List[Tuple[int, str, str]] = []

    for record_id, raw_date, old_sort, old_status in rows:
        iso, status = parse_record_date(raw_date)
        final_status[status] += 1
        desired_date = iso if status == STATUS_OK else (raw_date or "")
        desired_sort = iso if status == STATUS_OK else None
        if (desired_date, desired_sort, status) != (raw_date, old_sort, old_status):
            updates.append((desired_date, desired_sort, status, record_id))
            if status in (STATUS_AMBIGUOUS, STATUS_INVALID, STATUS_EMPTY) and len(examples) < 25:
                examples.append((record_id, raw_date or "", status))

    stats = {
        'total': len(rows),
        'updates': len(updates),
        'status_counts': dict(final_status),
        'ambiguous_or_invalid': sum(
            final_status.get(s, 0)
            for s in (STATUS_AMBIGUOUS, STATUS_INVALID, STATUS_EMPTY)
        ),
        'examples': examples,
        'applied': False,
    }

    if apply and updates:
        for chunk in _chunked(updates, max(1, batch_size)):
            conn.executemany(UPDATE_SQL, chunk)
            conn.commit()

    stats['applied'] = bool(apply and updates)
    if verbose:
        print(f"rows={stats['total']} updates={stats['updates']} "
              f"status={stats['status_counts']}")
        for record_id, value, status in examples:
            print(f"  review id={record_id} status={status} date={value!r}")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, help='Path to the SQLite database')
    parser.add_argument('--apply', action='store_true', help='Write changes (default: dry run)')
    parser.add_argument('--batch-size', type=int, default=500)
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()

    if not os.path.exists(args.db):
        print(f"ERROR: database not found: {args.db}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db, timeout=30)
    conn.execute('PRAGMA busy_timeout = 30000')
    try:
        stats = backfill(
            conn,
            apply=args.apply,
            batch_size=args.batch_size,
            verbose=args.verbose,
        )
    finally:
        conn.close()

    mode = 'APPLIED' if args.apply else 'DRY RUN'
    print(f"[{mode}] total={stats['total']} updates={stats['updates']} "
          f"status={stats['status_counts']} flagged_for_review={stats['ambiguous_or_invalid']}")
    if stats['examples']:
        print("Rows needing manual review (left unchanged):")
        for record_id, value, status in stats['examples']:
            print(f"  id={record_id} status={status} date={value!r}")
    if not args.apply:
        print("Re-run with --apply to write.")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())