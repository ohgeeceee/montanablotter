"""Idempotent schema changes for MTIBRS normalization.

The columns are deliberately additive: existing inserts that omit them keep
working and receive NULL/empty values until the pending-normalization job
runs.  ``ensure_normalization_schema`` is called by init_db.py and migrate()
so a fresh database and the production database converge.
"""

from __future__ import annotations

import sqlite3

NORMALIZATION_COLUMNS = {
    "records": [
        ("agency_name", "TEXT"),
        ("agency_source", "TEXT"),
        ("agency_confidence", "REAL"),
        ("mca_section", "TEXT"),
        ("mca_statute", "TEXT"),
        ("nibrs_code", "TEXT"),
        ("nibrs_category", "TEXT"),
        ("nibrs_against", "TEXT"),
        ("mtibrs_code", "TEXT"),
        ("ncic_codes", "TEXT"),
        ("normalized_charge", "TEXT"),
        ("normalization_status", "TEXT"),
        ("match_basis", "TEXT"),
        ("crosswalk_version", "TEXT"),
        ("normalized_at", "TEXT"),
        ("normalization_notes", "TEXT"),
        ("source_hash", "TEXT"),
    ],
    "jail_bookings": [
        ("agency_name", "TEXT"),
        ("agency_source", "TEXT"),
        ("agency_confidence", "REAL"),
        ("mca_section", "TEXT"),
        ("mca_statute", "TEXT"),
        ("nibrs_code", "TEXT"),
        ("nibrs_category", "TEXT"),
        ("nibrs_against", "TEXT"),
        ("mtibrs_code", "TEXT"),
        ("ncic_codes", "TEXT"),
        ("normalized_charge", "TEXT"),
        ("normalization_status", "TEXT"),
        ("match_basis", "TEXT"),
        ("crosswalk_version", "TEXT"),
        ("normalized_at", "TEXT"),
        ("normalization_notes", "TEXT"),
        ("source_hash", "TEXT"),
    ],
}

INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_records_normalization_status "
    "ON records(normalization_status, normalized_at)",
    "CREATE INDEX IF NOT EXISTS idx_records_mca_section ON records(mca_section)",
    "CREATE INDEX IF NOT EXISTS idx_records_nibrs_code ON records(nibrs_code)",
    "CREATE INDEX IF NOT EXISTS idx_records_agency_name ON records(agency_name)",
    "CREATE INDEX IF NOT EXISTS idx_jail_bookings_normalization_status "
    "ON jail_bookings(normalization_status, normalized_at)",
    "CREATE INDEX IF NOT EXISTS idx_jail_bookings_mca_section "
    "ON jail_bookings(mca_section)",
    "CREATE INDEX IF NOT EXISTS idx_jail_bookings_nibrs_code "
    "ON jail_bookings(nibrs_code)",
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def ensure_normalization_schema(conn: sqlite3.Connection) -> None:
    """Add normalization columns/indexes if missing. Safe to call repeatedly."""

    for table, columns in NORMALIZATION_COLUMNS.items():
        existing = _table_columns(conn, table)
        for name, ddl in columns:
            if name in existing:
                continue
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {ddl}')

    for statement in INDEXES:
        conn.execute(statement)
    conn.commit()