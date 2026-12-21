"""Tests for current-snapshot diffing: new bookings, inferred releases, partial-snapshot guard."""

import sqlite3

from services.ingestion.jail_bookings import _build_booking_payload, _sync_records
from services.ingestion.models import JailBookingRecord
from services.publishing.daily_arrests_blotter import _fetch_recent_releases


SCHEMA = """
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
    first_seen_at TEXT,
    last_seen_at TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS jail_booking_photos (
    booking_id INTEGER PRIMARY KEY REFERENCES jail_bookings(id) ON DELETE CASCADE,
    mime TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    image_bytes BLOB NOT NULL,
    thumb_bytes BLOB NOT NULL,
    source_url TEXT,
    fetched_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _source():
    return {
        "id": 1,
        "county_slug": "test",
        "county_name": "Test County",
        "facility_name": "Test Jail",
        "roster_url": "https://example.com/roster",
    }


def _record(source_record_id, person_name, charges, booking_at="2026-01-01 00:00:00"):
    return JailBookingRecord(
        source_record_id=source_record_id,
        person_name=person_name,
        age=None,
        booking_number=source_record_id,
        booking_at=booking_at,
        charges_summary=charges,
        source_url="https://example.com/roster",
    )


def _connect(tmp_path):
    conn = sqlite3.connect(tmp_path / "snapshot.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _add_existing(conn, source_record_id, person_name, charges, is_current=1):
    record = _record(source_record_id, person_name, charges)
    hash_id, raw_json = _build_booking_payload(_source(), record)
    conn.execute(
        """
        INSERT INTO jail_bookings
        (source_id, county_slug, county_name, facility_name, person_name, booking_number,
         booking_at, charges_summary, source_url, source_record_id, hash_id, raw_json,
         name_slug, booking_status, is_current, first_seen_at, last_seen_at,
         created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            1,
            "test",
            "Test County",
            "Test Jail",
            person_name,
            source_record_id,
            "2026-01-01 00:00:00",
            charges,
            "https://example.com/roster",
            source_record_id,
            hash_id,
            raw_json,
            "name",
            "current" if is_current else "released",
            is_current,
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:00",
        ),
    )


def test_sync_infers_new_bookings_and_releases(tmp_path):
    conn = _connect(tmp_path)
    _add_existing(conn, "old1", "Old, Person", "old charges")
    _add_existing(conn, "gone1", "Gone, Person", "gone charges")
    conn.commit()

    stats = _sync_records(
        conn,
        _source(),
        [
            _record("old1", "Old, Person", "old charges"),
            _record("new1", "New, Person", "new charges"),
        ],
    )

    assert stats.new_count == 1
    assert stats.missing_count == 1
    assert stats.updated_count == 0

    old = conn.execute(
        "SELECT is_current, booking_status FROM jail_bookings WHERE source_record_id='old1'"
    ).fetchone()
    assert old["is_current"] == 1
    assert old["booking_status"] == "current"

    gone = conn.execute(
        "SELECT is_current, booking_status, release_at, last_seen_at "
        "FROM jail_bookings WHERE source_record_id='gone1'"
    ).fetchone()
    assert gone["is_current"] == 0
    assert gone["booking_status"] == "released"
    assert gone["release_at"]
    assert gone["last_seen_at"]

    new = conn.execute(
        "SELECT is_current, booking_status, first_seen_at "
        "FROM jail_bookings WHERE source_record_id='new1'"
    ).fetchone()
    assert new["is_current"] == 1
    assert new["booking_status"] == "current"
    assert new["first_seen_at"]


def test_sync_skips_releases_when_snapshot_is_partial(tmp_path):
    conn = _connect(tmp_path)
    for i in range(10):
        _add_existing(conn, f"old{i}", f"Person {i}", f"charges {i}")
    conn.commit()

    stats = _sync_records(
        conn,
        _source(),
        [_record(f"old{i}", f"Person {i}", f"charges {i}") for i in range(4)],
    )

    assert stats.skipped_release_count == 6
    assert stats.missing_count == 0
    remaining = conn.execute(
        "SELECT COUNT(*) FROM jail_bookings WHERE is_current=1"
    ).fetchone()[0]
    assert remaining == 10


def test_sync_marks_releases_when_snapshot_is_majority(tmp_path):
    conn = _connect(tmp_path)
    for i in range(10):
        _add_existing(conn, f"old{i}", f"Person {i}", f"charges {i}")
    conn.commit()

    stats = _sync_records(
        conn,
        _source(),
        [_record(f"old{i}", f"Person {i}", f"charges {i}") for i in range(6)],
    )

    assert stats.skipped_release_count == 0
    assert stats.missing_count == 4
    released = conn.execute(
        "SELECT COUNT(*) FROM jail_bookings WHERE is_current=0"
    ).fetchone()[0]
    assert released == 4


def test_fetch_recent_releases_filters_window_and_status(tmp_path):
    conn = sqlite3.connect(tmp_path / "blotter.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.execute(
        """
        INSERT INTO jail_bookings
        (county_slug, county_name, facility_name, person_name, booking_number,
         booking_at, charges_summary, source_record_id, booking_status, is_current,
         release_at, last_seen_at)
        VALUES
        ('test','Test County','Test Jail','Recent, Person','1','2026-12-01 00:00:00',
         'charges','1','released',0,'2026-12-12 08:00:00','2026-12-12 08:00:00'),
        ('test','Test County','Test Jail','Old, Person','2','2026-12-01 00:00:00',
         'charges','2','released',0,'2026-12-01 08:00:00','2026-12-01 08:00:00'),
        ('test','Test County','Test Jail','Current, Person','3','2026-12-11 00:00:00',
         'charges','3','current',1,NULL,'2026-12-12 08:00:00')
        """
    )
    conn.commit()

    releases = _fetch_recent_releases(conn, "2026-12-11 00:00:00")

    assert [r["person_name"] for r in releases] == ["Recent, Person"]