"""Regression tests for the Hill County DOCX snapshot-ingest duplicate bug.

The 2026-12-31 HCSO roster was byte-identical to the 2026-12-29 roster, but
the old date-scoped ``source_record_id`` made the sync insert a second current
row per person (66 current rows for 33 people). These tests cover the fix:

* a re-dated re-send of the same roster updates the existing rows in place
  (``new=0``, no duplicate current pairs);
* a changed roster updates the changed booking and releases a dropped one;
* duplicate current rows left by the old bug are reconciled before the next
  sync, keeping the newest roster copy and preserving history;
* an empty payload never releases current rows;
* the PDF reader path is not part of the DOCX ingest.
"""

import sqlite3
import zipfile
from pathlib import Path

import pytest

import config
from services.ingestion.fetchers.havre_inmate import (
    _ingest_havre_once,
    fetch_havre_bookings,
    ingest_havre_roster,
)
from services.ingestion.jail_bookings import _build_booking_payload
from services.ingestion.models import JailBookingRecord

ROSTER_ROWS = [
    ["Name", "Age", "Date of Arrival", "Charges", "Bond"],
    ["DOE, JOHN", "35", "1/15/2026 14:30", "DUI - 1st offense", "Bond: $5,000 cash"],
    ["SMITH, JANE", "28", "2/20/2026 09:15", "Disorderly Conduct", "Bond: $2,500 cash"],
    ["ROE, RICHARD", "41", "3/5/2026 22:10", "Possession of Controlled Substance", "No bond"],
]

SOURCE_LIKE = {
    "id": 37,
    "county_slug": "hill",
    "county_name": "Hill",
    "facility_name": "Hill County Detention Center",
    "roster_url": "https://hillso.org",
}

SCHEMA = """
CREATE TABLE jail_booking_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    county_slug TEXT UNIQUE NOT NULL,
    county_name TEXT NOT NULL,
    facility_name TEXT NOT NULL,
    roster_url TEXT,
    phone TEXT,
    source_type TEXT NOT NULL DEFAULT 'official_roster',
    coverage_tier TEXT NOT NULL DEFAULT 'standard',
    is_enabled INTEGER NOT NULL DEFAULT 1,
    is_featured INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    last_success_at TEXT,
    latest_error TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE jail_bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER,
    county_slug TEXT NOT NULL,
    county_name TEXT NOT NULL,
    facility_name TEXT NOT NULL,
    person_name TEXT NOT NULL,
    age INTEGER,
    booking_number TEXT,
    booking_at TEXT,
    release_at TEXT,
    charges_summary TEXT DEFAULT '',
    source_url TEXT,
    source_record_id TEXT,
    hash_id TEXT,
    raw_json TEXT,
    name_slug TEXT,
    booking_status TEXT NOT NULL DEFAULT 'current',
    is_current INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT DEFAULT (datetime('now')),
    last_seen_at TEXT DEFAULT (datetime('now')),
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE jail_booking_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER,
    run_type TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'success',
    fetched_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    updated_count INTEGER NOT NULL DEFAULT 0,
    missing_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    completed_at TEXT,
    notes TEXT DEFAULT ''
);
"""

_CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>'
)
_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>'
    '</Relationships>'
)


def _build_docx(path: Path, rows: list[list[str]]) -> Path:
    """Build a minimal .docx with one table (the shape HCSO sends)."""

    def cell(text: str) -> str:
        safe = (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        return (
            '<w:tc><w:p><w:r><w:t xml:space="preserve">'
            f"{safe}</w:t></w:r></w:p></w:tc>"
        )

    body = "".join(
        "<w:tbl>"
        + "".join(
            "<w:tr>" + "".join(cell(value) for value in row) + "</w:tr>"
            for row in rows
        )
        + "</w:tbl>"
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        archive.writestr("_rels/.rels", _RELS_XML)
        archive.writestr("word/document.xml", document_xml)
    return path


def _insert_row(
    conn: sqlite3.Connection,
    *,
    source_record_id: str,
    person_name: str,
    booking_at: str,
    charges: str,
    is_current: bool = True,
) -> int:
    record = JailBookingRecord(
        source_record_id=source_record_id,
        person_name=person_name,
        age=None,
        booking_number="",
        booking_at=booking_at,
        charges_summary=charges,
        source_url=None,
    )
    hash_id, raw_json = _build_booking_payload(SOURCE_LIKE, record)
    cursor = conn.execute(
        """
        INSERT INTO jail_bookings (
            source_id, county_slug, county_name, facility_name, person_name, age,
            booking_number, booking_at, charges_summary, source_url, source_record_id,
            hash_id, raw_json, name_slug, booking_status, is_current,
            first_seen_at, last_seen_at, created_at, updated_at
        ) VALUES (
            :source_id, 'hill', 'Hill', 'Hill County Detention Center', :person_name, NULL,
            '', :booking_at, :charges, NULL, :source_record_id,
            :hash_id, :raw_json, 'test-person', :booking_status, :is_current,
            datetime('now'), datetime('now'), datetime('now'), datetime('now')
        )
        """,
        {
            "source_id": SOURCE_LIKE["id"],
            "person_name": person_name,
            "booking_at": booking_at,
            "charges": charges,
            "source_record_id": source_record_id,
            "hash_id": hash_id,
            "raw_json": raw_json,
            "booking_status": "current" if is_current else "released",
            "is_current": int(is_current),
        },
    )
    return int(cursor.lastrowid)


@pytest.fixture
def hill_db(tmp_path, monkeypatch):
    """A throwaway Hill DB on the test tmp path (under /tmp)."""
    db_path = tmp_path / "blotter.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    conn.execute(
        """
        INSERT INTO jail_booking_sources
            (id, county_slug, county_name, facility_name, roster_url, is_enabled)
        VALUES (37, 'hill', 'Hill', 'Hill County Detention Center', 'https://hillso.org', 0)
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    return db_path


def _current_rows(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT id, source_record_id, person_name, booking_at, charges_summary,
               is_current, release_at
        FROM jail_bookings
        WHERE county_slug = 'hill' AND is_current = 1
        ORDER BY id
        """
    ).fetchall()


def _duplicate_current_pairs(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT person_name, substr(booking_at, 1, 10) AS arrival, COUNT(*) AS copies
        FROM jail_bookings
        WHERE county_slug = 'hill' AND is_current = 1
        GROUP BY person_name, arrival
        HAVING COUNT(*) > 1
        """
    ).fetchall()


def _ingest(docx: Path, roster_date: str):
    return ingest_havre_roster(docx, roster_date=roster_date)


def test_reingesting_same_roster_updates_in_place_and_does_not_duplicate(
    hill_db, tmp_path
):
    docx = _build_docx(tmp_path / "20261231_JAILROSTER.docx", ROSTER_ROWS)

    first = _ingest(docx, "2026-12-29")
    assert (first.new_count, first.updated_count, first.missing_count) == (3, 0, 0)

    # The 12/31 email was byte-identical to 12/29: same content, new roster date.
    second = _ingest(docx, "2026-12-31")
    assert second.new_count == 0
    assert second.updated_count == 0
    assert second.missing_count == 0

    conn = sqlite3.connect(hill_db)
    conn.row_factory = sqlite3.Row
    try:
        assert len(_current_rows(conn)) == 3
        assert _duplicate_current_pairs(conn) == []
        # The existing rows were re-stamped to the 12/31 source id, not duplicated.
        assert all(
            "2026-12-31" in row["source_record_id"] for row in _current_rows(conn)
        )
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM jail_bookings WHERE county_slug = 'hill'"
        ).fetchone()["c"] == 3
    finally:
        conn.close()


def test_changed_roster_updates_changed_person_and_releases_dropped_person(
    hill_db, tmp_path
):
    docx = _build_docx(tmp_path / "20261229_JAILROSTER.docx", ROSTER_ROWS)
    assert _ingest(docx, "2026-12-29").new_count == 3

    changed_rows = [row[:] for row in ROSTER_ROWS]
    # Same person/arrival, new charges -> in-place update.
    changed_rows[2][3] = "Driving Under the Influence - 2nd offense"
    # Dropped person -> released, not deleted.
    changed_rows = [changed_rows[0], changed_rows[1], changed_rows[2]]
    docx2 = _build_docx(tmp_path / "20261231_JAILROSTER.docx", changed_rows)

    stats = _ingest(docx2, "2026-12-31")
    assert stats.new_count == 0
    assert stats.updated_count == 1
    assert stats.missing_count == 1

    conn = sqlite3.connect(hill_db)
    conn.row_factory = sqlite3.Row
    try:
        rows = _current_rows(conn)
        assert {(row["person_name"], row["charges_summary"]) for row in rows} == {
            ("Doe, John", "DUI - 1st offense; Bond $5,000 cash"),
            ("Smith, Jane", "Driving Under the Influence - 2nd offense; Bond $2,500 cash"),
        }
        released = [
            row for row in _current_rows(conn) if row["person_name"] == "Roe, Richard"
        ]
        assert released == []
        roe = conn.execute(
            "SELECT is_current, release_at, booking_status FROM jail_bookings "
            "WHERE person_name = 'Roe, Richard'"
        ).fetchone()
        assert roe["is_current"] == 0
        assert roe["booking_status"] == "released"
        assert roe["release_at"]
        assert _duplicate_current_pairs(conn) == []
    finally:
        conn.close()


def test_duplicate_current_rows_from_old_ingest_are_reconciled(hill_db, tmp_path):
    docx = _build_docx(tmp_path / "20261231_JAILROSTER.docx", ROSTER_ROWS)
    assert _ingest(docx, "2026-12-29").new_count == 3

    # Simulate the bug: a second, date-scoped copy of one booking left current.
    conn = sqlite3.connect(hill_db)
    conn.row_factory = sqlite3.Row
    try:
        original = conn.execute(
            "SELECT * FROM jail_bookings WHERE person_name = 'Doe, John' AND is_current = 1"
        ).fetchone()
        _insert_row(
            conn,
            source_record_id="havre-docx:2026-12-31:r1:doe-john",
            person_name=original["person_name"],
            booking_at=original["booking_at"],
            charges=original["charges_summary"],
        )
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) c FROM jail_bookings "
            "WHERE county_slug = 'hill' AND is_current = 1 "
            "AND person_name = 'Doe, John'"
        ).fetchone()["c"] == 2
    finally:
        conn.close()

    # Re-ingesting a newer roster must reconcile the duplicate and update the
    # kept row in place, not insert a third row.
    stats = _ingest(docx, "2027-01-01")
    assert stats.new_count == 0
    assert stats.missing_count == 0

    conn = sqlite3.connect(hill_db)
    conn.row_factory = sqlite3.Row
    try:
        assert len(_current_rows(conn)) == 3
        assert _duplicate_current_pairs(conn) == []
        doe_current = [
            row
            for row in _current_rows(conn)
            if row["person_name"] == "Doe, John"
        ]
        assert len(doe_current) == 1
        assert "2027-01-01" in doe_current[0]["source_record_id"]
        # The superseded 12/29 copy is released, not deleted.
        assert conn.execute(
            "SELECT COUNT(*) c FROM jail_bookings "
            "WHERE person_name = 'Doe, John' AND is_current = 0"
        ).fetchone()["c"] == 1
    finally:
        conn.close()


def test_empty_payload_refuses_to_release_current_rows(hill_db, tmp_path):
    conn = sqlite3.connect(hill_db)
    try:
        _insert_row(
            conn,
            source_record_id="havre-docx:2026-12-29:r1:doe-john",
            person_name="Doe, John",
            booking_at="2026-01-15 00:00:00",
            charges="DUI - 1st offense",
        )
        _insert_row(
            conn,
            source_record_id="havre-docx:2026-12-29:r2:smith-jane",
            person_name="Smith, Jane",
            booking_at="2026-02-20 00:00:00",
            charges="Disorderly Conduct",
        )
        conn.commit()
    finally:
        conn.close()

    empty_docx = _build_docx(tmp_path / "20261231_JAILROSTER.docx", ROSTER_ROWS[:1])
    parsed = fetch_havre_bookings(empty_docx, roster_date="2026-12-31")
    assert parsed == []

    # Direct sync path: refuse before marking any releases.
    with pytest.raises(RuntimeError, match="refusing to mark releases"):
        _ingest_havre_once(empty_docx, parsed)

    # Public ingest path also writes/releases nothing for an empty roster.
    stats = ingest_havre_roster(empty_docx, roster_date="2026-12-31")
    assert (stats.new_count, stats.updated_count, stats.missing_count) == (0, 0, 0)

    conn = sqlite3.connect(hill_db)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute(
            "SELECT COUNT(*) c FROM jail_bookings WHERE county_slug = 'hill' AND is_current = 1"
        ).fetchone()["c"] == 2
        assert conn.execute(
            "SELECT COUNT(*) c FROM jail_bookings WHERE county_slug = 'hill'"
        ).fetchone()["c"] == 2
    finally:
        conn.close()


def test_pdf_is_not_ingested_by_the_docx_pipeline(hill_db, tmp_path):
    pdf = tmp_path / "20261218_JAILROSTER.pdf"
    pdf.write_bytes(b"%PDF-1.4\n% test fixture\n")
    with pytest.raises(ValueError, match="expects a .docx"):
        _ingest(pdf, "2026-12-31")