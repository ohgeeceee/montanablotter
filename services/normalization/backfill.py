"""Backfill and pending-row normalization for records and jail bookings.

Usage:
    python -m services.normalization.backfill all --pending
    python -m services.normalization.backfill all --recheck
    python -m services.normalization.backfill records --force --dry-run

``--pending`` is the default and is what the cron job calls: it picks up rows
with no normalization, a stale source hash, or an older crosswalk.  ``--recheck``
recomputes every row's hash so edits to raw charges are picked up without
requiring ingesters to update the hash themselves.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from collections import Counter
from typing import Any, Iterable

from .crosswalk import load_crosswalk, load_crosswalk_meta
from .normalize import (
    CROSSWALK_VERSION,
    NormalizationResult,
    normalize_booking,
    normalize_record,
)
from .normalize import build_vocabulary
from .schema import ensure_normalization_schema

logger = logging.getLogger("services.normalization.backfill")


def _rows_as_dicts(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def _record_candidate_sql(recheck: bool) -> str:
    if recheck:
        return """
            SELECT r.*, b.filename AS blotter_filename, b.county AS blotter_county
            FROM records r
            LEFT JOIN blotters b ON b.id = r.blotter_id
            ORDER BY r.id
        """
    return """
        SELECT r.*, b.filename AS blotter_filename, b.county AS blotter_county
        FROM records r
        LEFT JOIN blotters b ON b.id = r.blotter_id
        WHERE r.normalization_status IS NULL
           OR r.source_hash IS NULL
           OR r.crosswalk_version IS NULL
           OR r.crosswalk_version != ?
        ORDER BY r.id
    """


def _booking_candidate_sql(recheck: bool) -> str:
    if recheck:
        return "SELECT jb.* FROM jail_bookings jb ORDER BY jb.id"
    return """
        SELECT jb.* FROM jail_bookings jb
        WHERE jb.normalization_status IS NULL
           OR jb.source_hash IS NULL
           OR jb.crosswalk_version IS NULL
           OR jb.crosswalk_version != ?
        ORDER BY jb.id
    """


def _iter_updates(
    conn: sqlite3.Connection,
    table: str,
    crosswalk,
    vocabulary: set[str],
    *,
    recheck: bool,
    limit: int | None,
) -> tuple[list[tuple[int, dict[str, Any], NormalizationResult]], int]:
    if table == "records":
        rows = _rows_as_dicts(
            conn.execute(
                _record_candidate_sql(recheck),
                () if recheck else (CROSSWALK_VERSION,),
            ).fetchall()
        )
        normalize = normalize_record
    elif table == "bookings":
        rows = _rows_as_dicts(
            conn.execute(
                _booking_candidate_sql(recheck),
                () if recheck else (CROSSWALK_VERSION,),
            ).fetchall()
        )
        normalize = normalize_booking
    else:
        raise ValueError(f"unknown table: {table}")

    if limit is not None:
        rows = rows[:limit]

    updates: list[tuple[int, dict[str, Any], NormalizationResult]] = []
    skipped = 0
    for row in rows:
        entity_id = int(row["id"])
        update, result = normalize(conn, row, crosswalk, vocabulary)
        if recheck and update.get("source_hash") == row.get("source_hash") and update.get("crosswalk_version") == row.get("crosswalk_version"):
            skipped += 1
            continue
        update["id"] = entity_id
        updates.append((entity_id, update, result))
    return updates, skipped


def _update_sql(table: str, update: dict[str, Any]) -> tuple[str, list[Any]]:
    fields = [key for key in update.keys() if key != "id"]
    assignments = ", ".join(f'"{key}" = ?' for key in fields)
    return f'UPDATE "{table}" SET {assignments} WHERE id = ?', [update[key] for key in fields] + [update["id"]]


def apply_updates(
    conn: sqlite3.Connection,
    table: str,
    updates: list[tuple[int, dict[str, Any], NormalizationResult]],
    *,
    batch_size: int,
    dry_run: bool,
) -> int:
    actual_table = "jail_bookings" if table == "bookings" else table
    if dry_run:
        return 0
    written = 0
    for start in range(0, len(updates), batch_size):
        batch = updates[start : start + batch_size]
        for _entity_id, update, _result in batch:
            sql, params = _update_sql(actual_table, update)
            conn.execute(sql, params)
            written += 1
        conn.commit()
    return written


def summarize(
    table: str,
    updates: list[tuple[int, dict[str, Any], NormalizationResult]],
    skipped: int,
    written: int,
    samples: list[dict[str, Any]],
) -> dict[str, Any]:
    status_counts = Counter(result.status for _entity_id, _update, result in updates)
    basis_counts = Counter(result.match_basis for _entity_id, _update, result in updates)
    return {
        "table": table,
        "candidates": len(updates) + skipped,
        "skipped_unchanged": skipped,
        "written": written,
        "status_counts": dict(status_counts),
        "basis_counts": dict(basis_counts),
        "samples": samples,
    }


def _make_samples(
    updates: list[tuple[int, dict[str, Any], NormalizationResult]],
    limit: int,
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for entity_id, update, result in updates[:limit]:
        samples.append(
            {
                "id": entity_id,
                "normalized_charge": result.normalized_charge[:500],
                "mca_section": result.mca_section,
                "nibrs_code": result.nibrs_code,
                "nibrs_category": result.nibrs_category,
                "agency_name": update.get("agency_name"),
                "match_basis": result.match_basis,
                "status": result.status,
                "notes": result.notes[:300],
            }
        )
    return samples


def _process_table(
    conn: sqlite3.Connection,
    table: str,
    crosswalk,
    vocabulary: set[str],
    *,
    recheck: bool,
    limit: int | None,
    batch_size: int,
    dry_run: bool,
    sample_limit: int,
) -> dict[str, Any]:
    updates, skipped = _iter_updates(
        conn, table, crosswalk, vocabulary, recheck=recheck, limit=limit
    )
    written = apply_updates(conn, table, updates, batch_size=batch_size, dry_run=dry_run)
    return summarize(table, updates, skipped, written, _make_samples(updates, sample_limit))


def run(
    entity: str = "all",
    *,
    pending: bool = True,
    recheck: bool = False,
    force: bool = False,
    dry_run: bool = False,
    limit: int | None = None,
    batch_size: int = 500,
    sample_limit: int = 10,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    conn = conn or _connect()
    ensure_normalization_schema(conn)
    crosswalk = load_crosswalk()
    vocabulary = build_vocabulary(crosswalk)
    meta = load_crosswalk_meta()

    if force:
        recheck = True
    if not pending and not recheck and not force:
        # Backwards-compatible explicit --pending-only flag: still pending.
        recheck = False

    tables = ["records", "bookings"] if entity == "all" else [entity]
    result: dict[str, Any] = {
        "crosswalk": {
            "version": CROSSWALK_VERSION,
            "source": meta.get("source_url"),
            "updated": meta.get("updated"),
            "mapped_rows": meta.get("rows"),
        },
        "dry_run": dry_run,
        "mode": "force" if force else ("recheck" if recheck else "pending"),
    }
    for table in tables:
        result[table] = _process_table(
            conn,
            table,
            crosswalk,
            vocabulary,
            recheck=recheck,
            limit=limit,
            batch_size=batch_size,
            dry_run=dry_run,
            sample_limit=sample_limit,
        )
    return result


def _connect() -> sqlite3.Connection:
    from db import get_db

    conn = get_db()
    conn.row_factory = sqlite3.Row
    return conn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entity", choices=["records", "bookings", "all"], nargs="?", default="all")
    parser.add_argument("--pending", action="store_true", help="process rows with no normalization/stale hash (default)")
    parser.add_argument("--recheck", action="store_true", help="recompute hashes and process changed rows")
    parser.add_argument("--force", action="store_true", help="reprocess every row")
    parser.add_argument("--dry-run", action="store_true", help="show mappings without writing")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")
    result = run(
        args.entity,
        pending=args.pending,
        recheck=args.recheck,
        force=args.force,
        dry_run=args.dry_run,
        limit=args.limit,
        batch_size=args.batch_size,
        sample_limit=args.samples,
    )
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())