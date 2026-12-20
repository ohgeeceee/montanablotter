"""Tests for the daily homepage front page photo."""

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

from services.publishing import front_page_photo as fpp


def _conn(tmp_path):
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE jail_bookings (
            id INTEGER PRIMARY KEY,
            county_name TEXT,
            facility_name TEXT,
            booking_at TEXT,
            is_current INTEGER DEFAULT 1
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE records (
            id INTEGER PRIMARY KEY,
            county TEXT,
            date TEXT,
            time TEXT,
            incident TEXT,
            location TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE posts (
            id INTEGER PRIMARY KEY,
            county TEXT,
            title TEXT,
            incident_date TEXT,
            created_at TEXT,
            audit_status TEXT
        )
        """
    )
    return conn


def _booking(conn, county, when, facility="Test Detention Facility"):
    conn.execute(
        "INSERT INTO jail_bookings (county_name, facility_name, booking_at) VALUES (?, ?, ?)",
        (county, facility, when),
    )


def _candidate(title, description, width=2400, height=1600):
    return {
        "title": title,
        "page": "https://commons.wikimedia.org/wiki/File:Example",
        "thumb": "https://upload.wikimedia.org/example.jpg",
        "width": width,
        "height": height,
        "artist": "Example Photographer",
        "license": "CC0",
        "description": description,
        "score": width * height,
    }


def _area(county="Missoula", count=8):
    return {
        "county": county,
        "kind": "bookings",
        "count": count,
        "detail": f"{count} bookings at Test Detention Facility in the last 24 hours.",
        "link_url": "/jail-bookings",
        "link_text": "See today's bookings",
        "latest_at": None,
    }


def _isolated_cache(tmp_path, monkeypatch):
    root = tmp_path / "static"
    monkeypatch.setattr(fpp, "STATIC_DIR", root)
    monkeypatch.setattr(fpp, "PHOTO_DIR", root / "front-page" / "photos")
    monkeypatch.setattr(fpp, "CURRENT_PATH", root / "front-page" / "current.json")
    return root


def test_select_area_prefers_latest_booking(tmp_path):
    conn = _conn(tmp_path)
    now = datetime(2026, 12, 18, 23, 0, 0)
    _booking(conn, "Yellowstone", (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"))
    _booking(conn, "Missoula", (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"))
    _booking(conn, "Missoula", (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))

    area = fpp.select_area(conn, now)

    assert area["county"] == "Missoula"
    assert area["kind"] == "bookings"
    assert area["count"] == 2
    assert "Missoula County Detention Facility" not in area["detail"]  # default facility
    assert "2 bookings" in area["detail"]
    assert area["link_url"] == "/jail-bookings"


def test_select_area_falls_back_to_recent_records(tmp_path):
    conn = _conn(tmp_path)
    now = datetime(2026, 12, 18, 23, 0, 0)
    conn.execute(
        "INSERT INTO records (county, date, time, incident, location) VALUES (?, ?, ?, ?, ?)",
        ("Yellowstone", "2026-12-15", "20:34", "Shoplifting", "Billings, MT"),
    )
    conn.execute(
        "INSERT INTO records (county, date, time, incident, location) VALUES (?, ?, ?, ?, ?)",
        ("Missoula", "2026-12-01", "12:00", "Theft", "Missoula, MT"),
    )

    area = fpp.select_area(conn, now)

    assert area["kind"] == "records"
    assert area["county"] == "Yellowstone"
    assert area["count"] == 1


def test_rank_candidates_drops_ads_and_histories_and_prefers_scenes():
    candidates = [
        _candidate("File:Business advertisement", "Advertisement for a law firm", 5000, 3000),
        _candidate("File:1890 Main Street", "Main Street, 1890", 4000, 3000),
        _candidate("File:Pastures", "Pastures outside town", 3000, 2000),
        _candidate("File:Downtown skyline", "Downtown skyline at dusk", 2600, 1700),
        _candidate("File:Courthouse steps", "County courthouse steps", 2200, 1400),
    ]

    ranked = fpp._rank_candidates(candidates)

    assert ranked[0]["title"] == "File:Downtown skyline"
    assert all("advertisement" not in c["title"].lower() for c in ranked)
    assert all("1890" not in c["title"] for c in ranked)


def test_build_writes_cache_and_image(tmp_path, monkeypatch):
    root = _isolated_cache(tmp_path, monkeypatch)
    monkeypatch.setattr(
        fpp,
        "_commons_candidates",
        lambda query: [_candidate("File:Missoula skyline", "Skyline of Missoula, Montana")],
    )

    def fake_download(url, dest):
        Image.new("RGB", (640, 480), (120, 40, 40)).save(dest, "JPEG", quality=80)

    monkeypatch.setattr(fpp, "_download", fake_download)

    out = fpp._build_for_area(_area(), now=datetime(2026, 12, 18, 12, 0, 0))

    assert out is not None
    assert out["county"] == "Missoula"
    assert out["file"].startswith("/static/front-page/photos/missoula/")
    img_path = root / out["file"].split("/static/", 1)[-1]
    assert img_path.exists() and img_path.stat().st_size > 0
    with Image.open(img_path) as image:
        assert image.format == "JPEG"

    saved = json.loads((root / "front-page/current.json").read_text())
    assert saved["date"] == "2026-12-18"
    assert "Wikimedia Commons" in saved["credit"]
    assert saved["page"].startswith("https://commons.wikimedia.org")


def test_context_returns_placeholder_when_cache_is_stale(tmp_path, monkeypatch):
    root = _isolated_cache(tmp_path, monkeypatch)
    monkeypatch.setattr(fpp, "_commons_candidates", lambda query: [_candidate("File:Skyline", "Skyline")])
    monkeypatch.setattr(
        fpp,
        "_download",
        lambda url, dest: Image.new("RGB", (320, 240), (20, 20, 20)).save(dest, "JPEG"),
    )
    built = fpp._build_for_area(_area(), now=datetime(2026, 12, 18, 12, 0, 0))
    assert built is not None

    current = json.loads((root / "front-page/current.json").read_text())
    current["date"] = "2026-12-17"
    (root / "front-page/current.json").write_text(json.dumps(current))

    conn = _conn(tmp_path)
    _booking(conn, "Missoula", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    ctx = fpp.front_page_context(conn, now=datetime(2026, 12, 18, 12, 0, 0))

    assert ctx is not None
    assert ctx["photo_url"] is None
    assert "Photo pending" in ctx["photo_caption"]
    assert ctx["headline"].startswith("Missoula County:")
    assert "booking" in ctx["headline"]


def test_choose_index_is_deterministic_per_day():
    first = fpp._choose_index(datetime(2026, 12, 18, 8, 0, 0), 5)
    second = fpp._choose_index(datetime(2026, 12, 18, 23, 0, 0), 5)
    next_day = fpp._choose_index(datetime(2026, 12, 19, 8, 0, 0), 5)

    assert first == second
    assert first != next_day