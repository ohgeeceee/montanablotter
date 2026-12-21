"""Tests for booking photo (mugshot) storage and sync behaviour."""

import base64
import hashlib
import io
import sqlite3

from PIL import Image

from services.ingestion.jail_bookings import _sync_records
from services.ingestion.models import JailBookingRecord
from services.ingestion.photos import (
    decode_photo_payload,
    prepare_photo,
    photo_url_for,
)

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
    charges_json TEXT,
    arresting_agency TEXT,
    source_url TEXT,
    source_record_id TEXT,
    booking_status TEXT NOT NULL DEFAULT 'current',
    is_current INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT DEFAULT (datetime('now')),
    last_seen_at TEXT DEFAULT (datetime('now')),
    notes TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    hash_id TEXT,
    raw_json TEXT,
    name_slug TEXT,
    normalization_status TEXT,
    normalization_notes TEXT,
    normalized_at TEXT,
    crosswalk_version TEXT,
    mtibrs_code TEXT,
    ncic_codes TEXT,
    normalized_charge TEXT,
    mca_section TEXT,
    mca_statute TEXT,
    nibrs_code TEXT,
    nibrs_category TEXT,
    nibrs_against TEXT,
    agency_name TEXT,
    agency_source TEXT,
    agency_confidence TEXT,
    match_basis TEXT,
    date_of_birth TEXT,
    source_hash TEXT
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


def _image_bytes(color=(180, 40, 40), size=(140, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _source() -> dict:
    return {
        "id": 1,
        "county_slug": "test",
        "county_name": "Test County",
        "facility_name": "Test Jail",
        "roster_url": "https://example.com/roster",
    }


def _record(source_record_id: str, color=(180, 40, 40), *, with_photo: bool = True,
            charges: str = "Example Charge") -> JailBookingRecord:
    photo = prepare_photo(_image_bytes(color)) if with_photo else None
    return JailBookingRecord(
        source_record_id=source_record_id,
        person_name="Example, Person",
        age=42,
        booking_number=source_record_id,
        booking_at="2026-01-01 00:00:00",
        charges_summary=charges,
        source_url="https://example.com/roster",
        photo=photo,
    )


def _connect(tmp_path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "photos.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def test_decode_photo_payload_handles_data_url_and_base64():
    raw = _image_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    assert decode_photo_payload(b64) == raw
    assert decode_photo_payload(f"data:image/jpeg;base64,{b64}") == raw
    assert decode_photo_payload("") is None
    assert decode_photo_payload("not an image") is None


def test_prepare_photo_builds_thumbnail():
    photo = prepare_photo(_image_bytes())
    assert photo is not None
    assert photo.mime == "image/jpeg"
    assert photo.width == 140 and photo.height == 180
    assert len(photo.thumb_bytes) < len(photo.image_bytes)
    thumb = Image.open(io.BytesIO(photo.thumb_bytes))
    assert max(thumb.size) <= 240


def test_photo_url_is_immutable_and_scoped_to_booking():
    url = photo_url_for(42, "abc" * 8)
    assert url == "/booking/42/photo/" + "abc" * 8 + ".jpg"
    assert photo_url_for(42, "abc" * 8, thumb=True) == (
        "/booking/42/thumb/" + "abc" * 8 + ".jpg"
    )


def test_sync_records_stores_photo_and_preserves_it_when_absent(tmp_path):
    conn = _connect(tmp_path)
    try:
        stats = _sync_records(conn, _source(), [_record("b-1")])
        assert stats.new_count == 1

        row = conn.execute(
            "SELECT sha256, width, height FROM jail_booking_photos WHERE booking_id = 1"
        ).fetchone()
        assert row is not None
        assert row["width"] == 140 and row["height"] == 180
        expected = hashlib.sha256(_image_bytes()).hexdigest()
        assert row["sha256"] == expected

        # A later snapshot with the same booking but no photo must not clear it.
        stats = _sync_records(conn, _source(), [_record("b-1", with_photo=False)])
        assert stats.updated_count == 0
        assert conn.execute("SELECT COUNT(*) FROM jail_booking_photos").fetchone()[0] == 1
    finally:
        conn.close()


def test_sync_records_replaces_photo_when_it_changes(tmp_path):
    conn = _connect(tmp_path)
    try:
        _sync_records(conn, _source(), [_record("b-2", color=(180, 40, 40))])
        old = conn.execute("SELECT sha256 FROM jail_booking_photos").fetchone()["sha256"]

        _sync_records(conn, _source(), [_record("b-2", color=(20, 90, 200))])
        new = conn.execute("SELECT sha256 FROM jail_booking_photos").fetchone()["sha256"]
        assert new != old
        assert conn.execute("SELECT COUNT(*) FROM jail_booking_photos").fetchone()[0] == 1
    finally:
        conn.close()