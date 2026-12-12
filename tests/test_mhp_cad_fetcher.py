"""Tests for the MHP CAD historical incident fetcher."""

from __future__ import annotations

import json
import sqlite3

from services.ingestion.fetchers.mhp_cad import (
    build_record,
    ensure_schema,
    is_dui,
    parse_highway,
    parse_timestamp,
    upsert_records,
)


def _row(
    incident_id: str,
    *,
    received: str = "12/12/2026 02:40:39",
    dispatched: str = "12/12/2026 02:52:56",
    arrived: str = "12/12/2026 02:52:56",
    incident_type: str = "COMP TRAFFIC HAZ",
    district: str = "",
    county: str = "SILVER BOW",
    location: str = "I90W MM216",
    cross: str = "",
    codes: list[str] | None = None,
    lat: float | None = 46.01081,
    lon: float | None = -112.702278,
) -> dict:
    return {
        "id": incident_id,
        "cells": [received, dispatched, arrived, incident_type, district, county, location, cross],
        "lat": lat,
        "lon": lon,
        "codes": codes or [],
        "window": "",
    }


def test_parse_timestamp_handles_24h_and_am_pm():
    assert parse_timestamp("12/12/2026 02:40:39") == "2026-12-12 02:40:39"
    assert parse_timestamp("12/12/2026 02:40:39 AM") == "2026-12-12 02:40:39"
    assert parse_timestamp("12/12/2026 12:05:00 AM") == "2026-12-12 00:05:00"
    assert parse_timestamp("12/12/2026 12:05:00 PM") == "2026-12-12 12:05:00"
    assert parse_timestamp("12/12/2026 14:40:39") == "2026-12-12 14:40:39"
    assert parse_timestamp(None) is None
    assert parse_timestamp("not a date") is None


def test_parse_highway_normalizes_routes_and_mile_markers():
    assert parse_highway("I90W MM216") == ("I-90", "216")
    assert parse_highway("I-15N MM125") == ("I-15", "125")
    assert parse_highway("US-93 N") == ("US-93", None)
    assert parse_highway("MT-35") == ("MT-35", None)
    assert parse_highway("US12 MM0") == ("US-12", "0")
    assert parse_highway("US HIGHWAY 10 W") == ("US-10", None)
    assert parse_highway("93/DELARCA") == ("US-93", None)
    assert parse_highway("INTERSTATE 90") == ("I-90", None)
    assert parse_highway("FRONTAGE RD") == (None, None)


def test_is_dui_requires_explicit_dui_codes():
    assert not is_dui(["VC07", "AD06"])
    assert is_dui(["VC01", "AD06", "AD12"])
    assert is_dui(["CC09", "AD04"])
    assert is_dui(["VC03", "AD08"])
    assert is_dui(["VC01", " DUI "])
    assert not is_dui(["VC07", "AD31"])
    assert not is_dui([])


def test_build_record_maps_cad_fields():
    record = build_record(
        _row(
            "MHP26CAD142696",
            incident_type="CRASH NO INJURY",
            district="BELT",
            county="GALLATIN",
            location="US191 MM47",
            cross="US-191 N",
            codes=["VC02", "AD06", "AD12"],
        )
    )
    assert record is not None
    assert record["external_id"] == "MHP26CAD142696"
    assert record["source"] == "mhp_cad"
    assert record["incident_type"] == "crash"
    assert record["severity"] == "minor"
    assert record["county"] == "GALLATIN"
    assert record["district"] == "BELT"
    assert record["highway"] == "US-191"
    assert record["mile_marker"] == "47"
    assert record["location"] == "US191 MM47"
    assert record["cross_street"] == "US-191 N"
    assert record["dui"] == 1
    assert "AD12" in (record["cad_codes"] or "")
    assert record["occurred_at"] == "2026-12-12 02:40:39"
    assert record["dispatch_at"] == "2026-12-12 02:52:56"
    assert record["arrived_at"] == "2026-12-12 02:52:56"
    assert record["road_status"] == "ARRIVED"
    assert record["status"] == "historical"
    assert json.loads(record["raw_html"])["id"] == "MHP26CAD142696"


def test_build_record_fatal_and_complaint():
    fatal = build_record(
        _row(
            "MHP26CAD142662",
            incident_type="CRASH FATAL",
            county="YELLOWSTONE",
            location="I90E MM443",
            codes=["CDUP", "AD08"],
        )
    )
    assert fatal is not None
    assert fatal["severity"] == "fatal"
    assert fatal["dui"] == 1
    assert fatal["highway"] == "I-90"
    assert fatal["mile_marker"] == "443"

    complaint = build_record(
        _row(
            "MHP26CAD142696",
            incident_type="COMP TRAFFIC HAZ",
            county="SILVER BOW",
            codes=["CC07", "AD07"],
        )
    )
    assert complaint is not None
    assert complaint["incident_type"] == "complaint"
    assert complaint["severity"] == "unknown"
    assert complaint["dui"] == 0


def test_build_record_skips_rows_without_incident_id():
    assert build_record({"id": "", "cells": ["x"], "lat": None, "lon": None, "codes": []}) is None


def test_ensure_schema_adds_cad_columns_to_legacy_table(tmp_path):
    conn = sqlite3.connect(tmp_path / "legacy.db")
    conn.execute(
        """
        CREATE TABLE crash_incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            external_id TEXT UNIQUE NOT NULL,
            source TEXT NOT NULL DEFAULT 'mhp_news',
            title TEXT NOT NULL,
            description TEXT,
            incident_type TEXT NOT NULL DEFAULT 'crash',
            severity TEXT NOT NULL DEFAULT 'unknown',
            status TEXT NOT NULL DEFAULT 'active',
            highway TEXT,
            mile_marker TEXT,
            nearest_city TEXT,
            county TEXT,
            lat REAL,
            lon REAL,
            injuries INTEGER,
            fatalities INTEGER,
            road_status TEXT,
            occurred_at TEXT,
            cleared_at TEXT,
            source_url TEXT,
            raw_html TEXT,
            first_seen_at TEXT DEFAULT (datetime('now')),
            last_updated_at TEXT DEFAULT (datetime('now')),
            created_at TEXT DEFAULT (datetime('now'))
        )
        """
    )
    ensure_schema(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(crash_incidents)")}
    for column in ("district", "location", "cross_street", "dispatch_at", "arrived_at", "dui", "cad_codes"):
        assert column in columns
    conn.close()


def test_upsert_is_idempotent_and_preserves_first_seen(tmp_path):
    conn = sqlite3.connect(tmp_path / "upsert.db")
    ensure_schema(conn)

    record = build_record(_row("MHP26CAD142696"))
    assert record is not None

    first = upsert_records(conn, [record])
    assert first["new"] == 1
    assert first["updated"] == 0
    assert first["failed"] == 0

    first_seen = conn.execute(
        "SELECT first_seen_at FROM crash_incidents WHERE external_id = ?",
        ("MHP26CAD142696",),
    ).fetchone()[0]

    second = upsert_records(conn, [record])
    assert second["new"] == 0
    assert second["updated"] == 1
    assert second["failed"] == 0

    count = conn.execute(
        "SELECT COUNT(*) FROM crash_incidents WHERE external_id = ?",
        ("MHP26CAD142696",),
    ).fetchone()[0]
    assert count == 1
    assert conn.execute(
        "SELECT first_seen_at FROM crash_incidents WHERE external_id = ?",
        ("MHP26CAD142696",),
    ).fetchone()[0] == first_seen
    conn.close()