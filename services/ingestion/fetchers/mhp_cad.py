"""MHP CAD historical incident log fetcher.

Montana Highway Patrol publishes a live/ historical CAD map at
https://app.doj.mt.gov/apps/SmartWebClient/CadView.aspx.  The historical
view loads the last 30 days of incidents (crashes, traffic complaints,
stranded vehicles, etc.) into an ASP.NET grid and exposes the same records
through the client-side ``grid.cpLocations`` JSON payload (ID, lat/lon,
CAD codes, and the popup window info).

This fetcher drives the page with headless Chromium, switches to Historical
mode, refreshes the grid, and merges:

* the grid rows (received/dispatched/arrived, incident type, district,
  county, location, cross street, and the incident number embedded in the
  county cell's popup link), with
* ``grid.cpLocations`` (coordinates and CAD disposition codes).

Records are upserted into ``crash_incidents`` keyed by the MHP incident
number.  DUI is flagged when a CAD disposition code is an explicit DUI /
implied-consent code (A04, A08, A10, A11, A12, A20-A26, A90, A94, A98) or
contains the literal "DUI".  AD06 is intentionally not treated as DUI on
its own: it is a generic disposition code that appears on many non-DUI
crashes, and the feed does not publish code descriptions.

Usage:
    python -m services.ingestion.fetchers.mhp_cad --dry-run
    python -m services.ingestion.fetchers.mhp_cad
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any

from services.ingestion.jail_bookings import _connect_db

logger = logging.getLogger("mhp_cad")

CAD_URL = "https://app.doj.mt.gov/apps/SmartWebClient/CadView.aspx"
CHROMIUM_CANDIDATES = (
    "/snap/bin/chromium",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/local/bin/chromium",
)

# ACD codes that are explicit DUI / implied-consent dispositions.  The CAD
# feed prefixes these with "AD" (A04 -> AD04, etc.).  AD06 is intentionally
# absent: it is a generic disposition code that appears on many non-DUI
# crashes and the feed does not publish a code dictionary.
DUI_CODES = {
    "AD04",
    "AD08",
    "AD10",
    "AD11",
    "AD12",
    *{f"AD{i}" for i in range(20, 27)},
    "AD90",
    "AD94",
    "AD98",
}

_TIMESTAMP_RE = re.compile(
    r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2}):(\d{2})\s*(AM|PM)?",
    re.IGNORECASE,
)

_MM_RE = re.compile(r"\bMM\.?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_INTERSTATE_RE = re.compile(r"\bI[-\s]?(\d{1,3})[NSWE]?\b", re.IGNORECASE)
_US_RE = re.compile(r"\bUS(?:\s+HIGHWAY)?[\s-]?(\d{1,3})\b", re.IGNORECASE)
_MT_RE = re.compile(r"\bMT[-\s]?(\d{1,3})\b", re.IGNORECASE)
_INTERSTATE_WORD_RE = re.compile(r"\bINTERSTATE\s+(\d{1,3})\b", re.IGNORECASE)
_BARE_ROUTE_RE = re.compile(r"^(\d{1,3})/")


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------
def parse_timestamp(value: str | None) -> str | None:
    """Parse a CAD timestamp into 'YYYY-MM-DD HH:MM:SS' (local Mountain Time)."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None

    match = _TIMESTAMP_RE.match(text)
    if match:
        month, day, year, hour, minute, second, ampm = match.groups()
        try:
            hour_i = int(hour)
            if ampm:
                ampm = ampm.upper()
                if ampm == "PM" and hour_i != 12:
                    hour_i += 12
                elif ampm == "AM" and hour_i == 12:
                    hour_i = 0
            dt = datetime(int(year), int(month), int(day), hour_i, int(minute), int(second))
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None

    for fmt in ("%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


def parse_highway(location: str | None) -> tuple[str | None, str | None]:
    """Return (normalized highway, mile marker) from a CAD location string."""
    if not location:
        return None, None
    text = str(location).strip()
    if not text:
        return None, None

    mm = _MM_RE.search(text)
    mile = mm.group(1) if mm else None

    match = _INTERSTATE_WORD_RE.search(text)
    if match:
        return f"I-{int(match.group(1))}", mile

    match = _INTERSTATE_RE.search(text)
    if match:
        return f"I-{int(match.group(1))}", mile

    match = _US_RE.search(text)
    if match:
        return f"US-{int(match.group(1))}", mile

    match = _MT_RE.search(text)
    if match:
        return f"MT-{int(match.group(1))}", mile

    match = _BARE_ROUTE_RE.match(text)
    if match:
        return f"US-{int(match.group(1))}", mile

    return None, mile


def is_dui(codes: list[str]) -> bool:
    """True when a CAD disposition code explicitly indicates DUI."""
    for code in codes:
        cleaned = str(code).strip().upper()
        if not cleaned:
            continue
        if "DUI" in cleaned:
            return True
        if cleaned in DUI_CODES:
            return True
    return False


def _type_is_crash(incident_type: str) -> bool:
    return str(incident_type).strip().upper().startswith("CRASH")


def _severity_for(incident_type: str) -> str:
    upper = str(incident_type).strip().upper()
    if "FATAL" in upper:
        return "fatal"
    if "NO INJURY" in upper:
        return "minor"
    if "INJURY" in upper:
        return "serious"
    if _type_is_crash(upper):
        return "minor"
    return "unknown"


def _road_status(dispatched: str | None, arrived: str | None) -> str:
    if arrived:
        return "ARRIVED"
    if dispatched:
        return "DISPATCHED"
    return "OPEN"


def build_record(row: dict[str, Any]) -> dict[str, Any] | None:
    """Convert one merged CAD grid row into a crash_incidents payload."""
    incident_id = str(row.get("id") or "").strip()
    if not incident_id:
        return None

    cells = list(row.get("cells") or [])
    while len(cells) < 8:
        cells.append("")
    received, dispatched, arrived, raw_type, district, county, location, cross = cells[:8]

    codes = [str(c).strip() for c in (row.get("codes") or []) if str(c).strip()]
    dui = 1 if is_dui(codes) else 0
    highway, mile = parse_highway(location)

    occurred_at = parse_timestamp(received)
    dispatch_at = parse_timestamp(dispatched) or occurred_at
    arrived_at = parse_timestamp(arrived)

    description_lines = [
        f"Incident: {incident_id}",
        f"Type: {raw_type or '—'}",
        f"County: {county or '—'}",
        f"District: {district or '—'}",
        f"Location: {location or '—'}",
        f"Cross street: {cross or '—'}",
        f"Received: {received or '—'}",
        f"Dispatched: {dispatched or '—'}",
        f"Arrived: {arrived or '—'}",
        f"Codes: {' · '.join(codes) or '—'}",
    ]
    if dui:
        description_lines.append("DUI: Yes (CAD disposition code is a DUI/implied-consent code)")
    description_lines.append(
        "Source: MHP CAD historical log (30-day window). MHP does not publish "
        "narrative remarks in this feed."
    )

    raw_payload = {
        "id": incident_id,
        "cells": cells,
        "lat": row.get("lat"),
        "lon": row.get("lon"),
        "codes": codes,
        "window": row.get("window"),
    }

    return {
        "external_id": incident_id,
        "source": "mhp_cad",
        "title": f"MHP {raw_type or 'Incident'} — {county or 'Montana'}",
        "description": "\n".join(description_lines),
        "incident_type": "crash" if _type_is_crash(raw_type) else "complaint",
        "severity": _severity_for(raw_type),
        "status": "historical",
        "highway": highway,
        "mile_marker": mile,
        "nearest_city": None,
        "county": county or None,
        "lat": row.get("lat"),
        "lon": row.get("lon"),
        "injuries": None,
        "fatalities": None,
        "road_status": _road_status(dispatched, arrived),
        "occurred_at": occurred_at,
        "cleared_at": None,
        "source_url": CAD_URL,
        "raw_html": json.dumps(raw_payload, ensure_ascii=False, default=str),
        "district": district or None,
        "location": location or None,
        "cross_street": cross or None,
        "dispatch_at": dispatch_at,
        "arrived_at": arrived_at,
        "dui": dui,
        "cad_codes": " · ".join(codes) if codes else None,
    }


# ---------------------------------------------------------------------------
# Schema / upsert
# ---------------------------------------------------------------------------
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS crash_incidents (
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
    district TEXT,
    location TEXT,
    cross_street TEXT,
    dispatch_at TEXT,
    arrived_at TEXT,
    dui INTEGER NOT NULL DEFAULT 0,
    cad_codes TEXT,
    first_seen_at TEXT DEFAULT (datetime('now')),
    last_updated_at TEXT DEFAULT (datetime('now')),
    created_at TEXT DEFAULT (datetime('now'))
)
"""

_EXTRA_COLUMNS = (
    ("district", "TEXT"),
    ("location", "TEXT"),
    ("cross_street", "TEXT"),
    ("dispatch_at", "TEXT"),
    ("arrived_at", "TEXT"),
    ("dui", "INTEGER NOT NULL DEFAULT 0"),
    ("cad_codes", "TEXT"),
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA_SQL)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(crash_incidents)")}
    for column, definition in _EXTRA_COLUMNS:
        if column not in existing:
            conn.execute(f"ALTER TABLE crash_incidents ADD COLUMN {column} {definition}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_crash_incidents_mhp_cad "
        "ON crash_incidents(source, occurred_at)"
    )
    conn.commit()


_UPSERT_SQL = """
INSERT INTO crash_incidents (
    external_id, source, title, description, incident_type, severity, status,
    highway, mile_marker, nearest_city, county, lat, lon, injuries, fatalities,
    road_status, occurred_at, cleared_at, source_url, raw_html,
    district, location, cross_street, dispatch_at, arrived_at, dui, cad_codes,
    first_seen_at, last_updated_at, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
          ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'), datetime('now'))
ON CONFLICT(external_id) DO UPDATE SET
    title=excluded.title,
    description=excluded.description,
    incident_type=excluded.incident_type,
    severity=excluded.severity,
    status=excluded.status,
    highway=excluded.highway,
    mile_marker=excluded.mile_marker,
    nearest_city=excluded.nearest_city,
    county=excluded.county,
    lat=excluded.lat,
    lon=excluded.lon,
    injuries=excluded.injuries,
    fatalities=excluded.fatalities,
    road_status=excluded.road_status,
    occurred_at=excluded.occurred_at,
    cleared_at=excluded.cleared_at,
    source_url=excluded.source_url,
    raw_html=excluded.raw_html,
    district=excluded.district,
    location=excluded.location,
    cross_street=excluded.cross_street,
    dispatch_at=excluded.dispatch_at,
    arrived_at=excluded.arrived_at,
    dui=excluded.dui,
    cad_codes=excluded.cad_codes,
    last_updated_at=excluded.last_updated_at
"""


def upsert_records(conn: sqlite3.Connection, records: list[dict[str, Any]]) -> dict[str, int]:
    """Upsert parsed records; return new/updated/failed counts."""
    new = updated = failed = 0
    try:
        conn.execute("BEGIN")
        for record in records:
            try:
                exists = conn.execute(
                    "SELECT 1 FROM crash_incidents WHERE external_id = ?",
                    (record["external_id"],),
                ).fetchone()
                conn.execute(
                    _UPSERT_SQL,
                    (
                        record["external_id"],
                        record["source"],
                        record["title"],
                        record["description"],
                        record["incident_type"],
                        record["severity"],
                        record["status"],
                        record["highway"],
                        record["mile_marker"],
                        record["nearest_city"],
                        record["county"],
                        record["lat"],
                        record["lon"],
                        record["injuries"],
                        record["fatalities"],
                        record["road_status"],
                        record["occurred_at"],
                        record["cleared_at"],
                        record["source_url"],
                        record["raw_html"],
                        record["district"],
                        record["location"],
                        record["cross_street"],
                        record["dispatch_at"],
                        record["arrived_at"],
                        record["dui"],
                        record["cad_codes"],
                    ),
                )
                if exists:
                    updated += 1
                else:
                    new += 1
            except Exception:  # noqa: BLE001 - one bad row must not lose the batch
                failed += 1
                logger.exception("Failed to upsert %s", record.get("external_id"))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"new": new, "updated": updated, "failed": failed, "total": len(records)}


# ---------------------------------------------------------------------------
# Playwright extraction
# ---------------------------------------------------------------------------
_EXTRACT_JS = """
() => {
  const locs = JSON.parse(grid.cpLocations || '[]');
  const byId = new Map(locs.filter(Boolean).map(x => [x.ID, x]));
  const out = [];
  document.querySelectorAll('#gvCAD tr.dxgvDataRow').forEach((tr, i) => {
    const tds = [...tr.querySelectorAll('td')].map(td => (td.innerText || '').trim());
    const link = tr.querySelector('td a[onclick*="popUP_MapInfo"]');
    let id = '';
    if (link) {
      const match = link.getAttribute('onclick').match(/popUP_MapInfo\\(['"]?([^'")]+)/);
      if (match) id = match[1];
    }
    const loc = id ? byId.get(id) : null;
    out.push({
      i,
      id,
      cells: tds,
      lat: loc ? loc.Latitude : null,
      lon: loc ? loc.Longitude : null,
      codes: loc ? [loc.Code1, loc.Code2, loc.Code3, loc.Code4, loc.Code5].filter(Boolean) : [],
      window: loc ? loc.WindowInfo : null
    });
  });
  return out;
}
"""


def _chromium_path() -> str | None:
    for candidate in CHROMIUM_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    return None


def fetch_cad_rows(timeout_ms: int = 90000) -> list[dict[str, Any]]:
    """Load the historical CAD grid and return merged row dicts."""
    from playwright.sync_api import sync_playwright

    executable = _chromium_path()
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage"],
    }
    if executable:
        launch_kwargs["executable_path"] = executable

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        try:
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1400, "height": 1000},
            )
            page = context.new_page()
            page.goto(CAD_URL, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=30000)
            except Exception:
                pass
            page.wait_for_timeout(6000)

            page.evaluate(
                "() => { MapModeComboBox.SetValue('Historical'); "
                "MapModeComboBox_TextChanged(); }"
            )
            page.wait_for_timeout(2000)
            try:
                page.locator("#RefreshButton").click()
            except Exception:
                page.evaluate("() => document.getElementById('RefreshButton').click()")

            page.wait_for_function(
                "() => document.querySelectorAll('#gvCAD tr.dxgvDataRow').length > 10",
                timeout=timeout_ms,
            )
            page.wait_for_function(
                "() => { try { return JSON.parse(grid.cpLocations || '[]').length > 10; } "
                "catch (e) { return false; } }",
                timeout=timeout_ms,
            )
            page.wait_for_timeout(5000)
            rows = page.evaluate(_EXTRACT_JS)
            return rows
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _summary(rows: list[dict[str, Any]], records: list[dict[str, Any]], stats: dict[str, int] | None = None) -> dict[str, Any]:
    times = [r["occurred_at"] for r in records if r.get("occurred_at")]
    result = {
        "fetched_rows": len(rows),
        "parsed_records": len(records),
        "skipped_no_id": sum(1 for r in rows if not str(r.get("id") or "").strip()),
        "dui_records": sum(1 for r in records if r.get("dui")),
        "oldest": min(times) if times else None,
        "newest": max(times) if times else None,
    }
    if stats:
        result.update(stats)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest MHP CAD historical incidents")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and parse without writing")
    parser.add_argument("--limit", type=int, default=0, help="Limit records processed (0 = all)")
    parser.add_argument("--json", action="store_true", help="Print a JSON summary")
    parser.add_argument("--timeout", type=int, default=90000, help="Playwright timeout in ms")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    try:
        rows = fetch_cad_rows(args.timeout)
    except Exception as exc:  # noqa: BLE001
        logger.error("MHP CAD fetch failed: %s", exc)
        print(f"ERROR: MHP CAD fetch failed: {exc}", file=sys.stderr)
        return 1

    if len(rows) < 100:
        logger.error("MHP CAD returned only %d rows; refusing to ingest a partial/empty grid", len(rows))
        print(f"ERROR: MHP CAD returned only {len(rows)} rows; refusing to ingest", file=sys.stderr)
        return 1

    records: list[dict[str, Any]] = []
    skipped = 0
    for row in rows:
        record = build_record(row)
        if record is None:
            skipped += 1
        else:
            records.append(record)
    if args.limit and args.limit > 0:
        records = records[: args.limit]

    stats: dict[str, int] | None = None
    if args.dry_run:
        print(json.dumps(_summary(rows, records), default=str))
        return 0

    conn = _connect_db()
    try:
        ensure_schema(conn)
        stats = upsert_records(conn, records)
    finally:
        conn.close()

    summary = _summary(rows, records, stats)
    summary["skipped_no_id"] = skipped
    if args.json:
        print(json.dumps(summary, default=str))
    else:
        print(
            "MHP CAD: fetched={fetched_rows} parsed={parsed_records} "
            "skipped_no_id={skipped_no_id} new={new} updated={updated} failed={failed} "
            "dui={dui_records} oldest={oldest} newest={newest}".format(**summary)
        )
    return 0 if stats and stats.get("failed") == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())