#!/usr/bin/env python3
"""Backfill records.time_sort / records.time_parse_status.

Raw times are never rewritten or guessed.  Parseable times get a canonical
HH:MM:SS sort key; ambiguous/invalid/empty values keep their raw text and a
NULL sort key so they sort last and can be reviewed.  Safe to dry-run and
re-run; applying is idempotent.
"""

import argparse
import sqlite3
import sys

from core.record_times import (
    STATUS_AMBIGUOUS,
    STATUS_EMPTY,
    STATUS_INVALID,
    STATUS_OK,
    parse_record_time,
)

BATCH_SIZE = 1000


def ensure_columns(conn: sqlite3.Connection) -> None:
    """Add time_sort/time_parse_status and their indexes if missing."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(records)")}
    if "time_sort" not in existing:
        conn.execute("ALTER TABLE records ADD COLUMN time_sort TEXT")
    if "time_parse_status" not in existing:
        conn.execute(
            "ALTER TABLE records ADD COLUMN time_parse_status TEXT NOT NULL DEFAULT 'ok'"
        )
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(records)")}
    if "idx_records_time_sort" not in indexes:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_records_time_sort ON records(time_sort)")
    if "idx_records_time_sort_status" not in indexes:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_time_sort_status "
            "ON records(time_sort, time_parse_status)"
        )
    conn.commit()


def backfill(conn: sqlite3.Connection, apply: bool = False, verbose: bool = False):
    """Return counts; writes only when ``apply`` is true."""
    ensure_columns(conn)
    total = updates = 0
    counts = {STATUS_OK: 0, STATUS_AMBIGUOUS: 0, STATUS_INVALID: 0, STATUS_EMPTY: 0}
    examples = []
    batch = []

    def flush() -> None:
        nonlocal updates, batch
        if not apply:
            batch = []
            return
        if batch:
            conn.executemany(
                "UPDATE records SET time_sort = ?, time_parse_status = ? WHERE id = ?",
                batch,
            )
            updates += len(batch)
            batch = []

    for record_id, raw, current_sort, current_status in conn.execute(
        "SELECT id, time, time_sort, time_parse_status FROM records ORDER BY id"
    ):
        total += 1
        sort, status = parse_record_time(raw)
        if status != STATUS_OK:
            sort = None
        counts[status] = counts.get(status, 0) + 1
        if status != STATUS_OK and len(examples) < 20:
            examples.append((record_id, raw, status))
        if current_sort == sort and current_status == status:
            continue
        batch.append((sort, status, record_id))
        if apply and len(batch) >= BATCH_SIZE:
            flush()
    flush()
    if apply:
        conn.commit()

    return {
        "total": total,
        "updates": updates,
        "status_counts": counts,
        "ambiguous_or_invalid": sum(
            counts.get(status, 0) for status in (STATUS_AMBIGUOUS, STATUS_INVALID)
        ),
        "examples": examples,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Backfill record time sort keys")
    parser.add_argument("--db", default=None, help="SQLite database path")
    parser.add_argument("--apply", action="store_true", help="write updates (default: dry run)")
    parser.add_argument("--verbose", action="store_true", help="print per-status and example rows")
    args = parser.parse_args(argv)

    from init_db import DB_PATH

    conn = sqlite3.connect(args.db or DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        stats = backfill(conn, apply=args.apply, verbose=args.verbose)
    finally:
        conn.close()

    print(
        f"total={stats['total']} updates={stats['updates']} "
        f"ambiguous_or_invalid={stats['ambiguous_or_invalid']} "
        f"status_counts={stats['status_counts']}"
    )
    if args.verbose:
        for record_id, raw, status in stats["examples"]:
            print(f"  id={record_id} status={status} time={raw!r}")
    if not args.apply:
        print("Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())