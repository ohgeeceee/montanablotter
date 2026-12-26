"""
billings_police_fetcher.py
==========================
Pull Billings Police Department incident reports (NIBRS) into Montana Blotter.

Billings publishes a public, keyless ArcGIS FeatureServer of NIBRS incident
rows (callid / offenseid / nibrscode / fulladdr / reportdate / casestatus).
It is the largest single agency feed in the state; Yellowstone County's
blotter track otherwise gets nothing from the city itself.

Usage:
    venv/bin/python3 -m services.ingestion.fetchers.billings --days-back 7
    venv/bin/python3 -m services.ingestion.fetchers.billings --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from core.record_dates import canonical_record_values
from core.record_times import canonical_record_time_values

import requests

import config
from core.dedupe import incident_keys
from core.pipeline_state import (
    ensure_ingestion_job,
    ensure_source_document,
    get_ingestion_job_status,
    increment_ingestion_retry,
    log_pipeline_event,
    set_ingestion_job_status,
    sha256_text,
)
from services.blotter.processor import _publish_blotter_outputs

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DatasetConfig:
    key: str
    label: str
    source_type: str
    county: str
    city: str
    agency_name: str
    service_url: str
    date_field: str
    default_days_back: int


DATASETS: dict[str, DatasetConfig] = {
    "crime": DatasetConfig(
        key="crime",
        label="Billings Police Incident Reports",
        source_type="billings_incident_reports",
        county="Yellowstone",
        city="Billings",
        agency_name="Billings Police Department",
        service_url=(
            "https://billingsgis.com/hosting/rest/services/Hosted/"
            "Crimes_dashboardview_b63116d79f0e4b4b82e3493aa124d6b6/FeatureServer/0"
        ),
        date_field="reportdate",
        default_days_back=7,
    ),
}

SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com)",
        "Accept": "application/json, text/plain, */*",
    }
)

DB_TIMEOUT_SECONDS = float(getattr(config, "DB_TIMEOUT_SECONDS", 30))
DB_BUSY_TIMEOUT_MS = int(getattr(config, "DB_BUSY_TIMEOUT_MS", 30000))


def _connect_db() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=DB_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_MS}")
    return conn


def _table_has_column(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return any(row[1] == column_name for row in rows)


def _load_existing_incident_keys(
    conn: sqlite3.Connection,
    county: str,
    rows: list[dict[str, Any]],
) -> set[str]:
    """Look up already-stored incidents for the incoming window.

    SQLite caps a statement at ~999 bound variables, so a large backfill must
    be chunked; a single IN (...) over a few thousand cfs numbers raises
    'too many SQL variables'.
    """
    raw_dates = sorted({(row.get("date") or "").strip() for row in rows if row.get("date")})
    cfs_numbers = sorted({(row.get("cfs_number") or "").strip() for row in rows if row.get("cfs_number")})
    if not raw_dates and not cfs_numbers:
        return set()

    found: set[str] = set()

    def collect(where: str, params: list[str]) -> None:
        cursor = conn.execute(f"SELECT * FROM records WHERE {where}", params)
        for record in cursor.fetchall():
            item = dict(record)
            found.update(incident_keys(item, county=item.get("county") or county))

    chunk = 400
    for i in range(0, len(raw_dates), chunk):
        batch = raw_dates[i : i + chunk]
        placeholders = ",".join("?" for _ in batch)
        collect(f"(county = ? AND date IN ({placeholders}))", [county, *batch])
    for i in range(0, len(cfs_numbers), chunk):
        batch = cfs_numbers[i : i + chunk]
        placeholders = ",".join("?" for _ in batch)
        collect(f"(county = ? AND cfs_number IN ({placeholders}))", [county, *batch])
    return found


def _window_bounds(days_back: int) -> tuple[datetime, datetime]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=max(days_back, 1))
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    end = end.replace(hour=23, minute=59, second=59, microsecond=999999)
    return start, end


def _latest_report_date(dataset: DatasetConfig) -> datetime | None:
    """Billings publishes NIBRS in batches and can lag the wall clock by weeks.

    Anchoring the window to 'now' silently returns zero rows whenever the feed
    is behind, so anchor to the newest reportdate the service actually has.
    """
    params = {
        "where": "1=1",
        "outFields": dataset.date_field,
        "returnGeometry": "false",
        "f": "json",
        "orderByFields": f"{dataset.date_field} DESC",
        "resultRecordCount": 1,
    }
    try:
        resp = SESSION.get(f"{dataset.service_url}/query", params=params, timeout=60)
        resp.raise_for_status()
        features = resp.json().get("features") or []
        if not features:
            return None
        value = (features[0].get("attributes") or {}).get(dataset.date_field)
        if value is None:
            return None
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except Exception as exc:  # pragma: no cover - network guard
        logger.warning("Could not read latest reportdate for %s: %s", dataset.key, exc)
        return None


def _fetch_features(dataset: DatasetConfig, days_back: int) -> tuple[list[dict[str, Any]], datetime, datetime]:
    latest = _latest_report_date(dataset)
    if latest is not None:
        end = latest
    else:
        end = datetime.now(timezone.utc)
    start = end - timedelta(days=max(days_back, 1))
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    end = end.replace(hour=23, minute=59, second=59, microsecond=999999)

    # reportdate is an esriFieldTypeDate column: query with TIMESTAMP literals.
    where = (
        f"{dataset.date_field} >= TIMESTAMP '{start.strftime('%Y-%m-%d %H:%M:%S')}'"
        f" AND {dataset.date_field} <= TIMESTAMP '{end.strftime('%Y-%m-%d %H:%M:%S')}'"
    )

    offset = 0
    page_size = 1000
    features: list[dict[str, Any]] = []
    logger.info("Fetching %s from %s to %s", dataset.label, start.isoformat(), end.isoformat())

    while True:
        params = {
            "where": where,
            "outFields": "*",
            "returnGeometry": "false",
            "f": "json",
            "resultOffset": offset,
            "resultRecordCount": page_size,
            "orderByFields": f"{dataset.date_field} ASC",
        }
        resp = SESSION.get(f"{dataset.service_url}/query", params=params, timeout=90)
        resp.raise_for_status()
        payload = resp.json()
        if "error" in payload:
            raise RuntimeError(f"ArcGIS error for {dataset.key}: {payload['error']}")
        batch = payload.get("features") or []
        features.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
        if offset > 200000:
            logger.warning("Stopping pagination at %s records", offset)
            break

    return features, start, end


def _format_date(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)) or str(value).strip().isdigit():
            return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _format_time(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)) or str(value).strip().isdigit():
            return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).strftime("%H:%M")
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%H:%M")
    except Exception:
        return ""


def _public_location(address: str, district: str = "") -> str:
    """City-level location label for publication.

    The NIBRS feed carries each incident's exact street address, including
    residences. Stored verbatim it trips the blotter PII auditor
    (`_RE_STREET_ADDR` flags any numbered street address, block level included),
    which keeps the post out of every public feed — those queries only select
    `audit_status = 'clean'`. The other blotter counties publish city-level
    locations for the same reason, so match that and use the police district as
    the useful locational cue.
    """
    area = (district or "").strip()
    if area:
        return f"{area.title()} area, Billings, MT"
    return "Billings, MT"


def _normalise_crime(attributes: dict[str, Any], dataset: DatasetConfig) -> dict[str, Any]:
    callid = str(attributes.get("callid") or "").strip()
    raw_offenseid = str(attributes.get("offenseid") or "").strip()
    # ArcGIS renders missing sequence values as the literal string "nan"
    # (e.g. "2026-00077176-nan"); fall back to the call id for those.
    offenseid = "" if "nan" in raw_offenseid.lower() else raw_offenseid
    nibrs_desc = (attributes.get("nibrsdesc") or "").strip()
    nibrs_offense = (attributes.get("nibrsoffense") or "").strip()
    incident_type = nibrs_desc or nibrs_offense or (attributes.get("nibrscode") or "").strip() or "Police Incident"

    location = _public_location(attributes.get("fulladdr") or "", attributes.get("district") or "")

    detail_parts = []
    if nibrs_offense and nibrs_offense != incident_type:
        detail_parts.append(f"Offense: {nibrs_offense}")
    if attributes.get("nibrscode"):
        detail_parts.append(f"NIBRS code: {attributes['nibrscode']}")
    if attributes.get("statute"):
        detail_parts.append(f"Statute: {attributes['statute']}")
    if attributes.get("casestatus"):
        detail_parts.append(f"Case status: {attributes['casestatus']}")
    if attributes.get("district"):
        detail_parts.append(f"District: {attributes['district']}")
    if attributes.get("beat"):
        detail_parts.append(f"Beat: {attributes['beat']}")
    if attributes.get("locatedesc"):
        detail_parts.append(f"Location type: {attributes['locatedesc']}")
    if callid:
        detail_parts.append(f"Case: {callid}")

    return {
        "cfs_number": offenseid or callid or f"billings-{attributes.get('objectid')}",
        "date": _format_date(attributes.get("reportdate")),
        "time": _format_time(attributes.get("reportdate")),
        "incident_type": incident_type,
        "incident": incident_type,
        "location": location,
        "details": "; ".join(detail_parts),
        "county": dataset.county,
        "officer": (attributes.get("officer") or "").strip(),
    }


def _normalise_rows(dataset: DatasetConfig, features: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for feature in features:
        attributes = feature.get("attributes") or {}
        rows.append(_normalise_crime(attributes, dataset))
    return [row for row in rows if row.get("date")]


def _insert_blotter(
    conn: sqlite3.Connection,
    dataset: DatasetConfig,
    rows: list[dict[str, Any]],
    source_document_id: int,
    source_label: str,
) -> int:
    cursor = conn.cursor()
    has_source_type = _table_has_column(conn, "blotters", "source_type")
    has_source_doc = _table_has_column(conn, "blotters", "source_document_id")

    if has_source_type and has_source_doc:
        cursor.execute(
            "INSERT INTO blotters (filename, county, incident_count, source_type, source_document_id) VALUES (?, ?, ?, ?, ?)",
            (source_label, dataset.county, len(rows), dataset.source_type, source_document_id),
        )
    elif has_source_type:
        cursor.execute(
            "INSERT INTO blotters (filename, county, incident_count, source_type) VALUES (?, ?, ?, ?)",
            (source_label, dataset.county, len(rows), dataset.source_type),
        )
    elif has_source_doc:
        cursor.execute(
            "INSERT INTO blotters (filename, county, incident_count, source_document_id) VALUES (?, ?, ?, ?)",
            (source_label, dataset.county, len(rows), source_document_id),
        )
    else:
        cursor.execute(
            "INSERT INTO blotters (filename, county, incident_count) VALUES (?, ?, ?)",
            (source_label, dataset.county, len(rows)),
        )

    if cursor.lastrowid is None:
        raise RuntimeError(f"Failed to insert blotter row for {dataset.key}")
    blotter_id = int(cursor.lastrowid)

    for row in rows:
        stored_date, date_sort, date_status = canonical_record_values(row.get("date"))
        stored_time, time_sort, time_status = canonical_record_time_values(row.get("time"))
        cursor.execute(
            """
            INSERT INTO records
                (blotter_id, cfs_number, date, date_sort, date_parse_status,
                 time_sort, time_parse_status, time, incident_type, incident,
                 location, details, county, officer,
                 agency_name, agency_source, agency_confidence)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                blotter_id,
                row["cfs_number"],
                stored_date,
                date_sort,
                date_status,
                time_sort,
                time_status,
                stored_time,
                row["incident_type"],
                row["incident"],
                row["location"],
                row["details"],
                row["county"],
                row["officer"],
                dataset.agency_name,
                "billings_arcgis",
                1.0,
            ),
        )

    # Keep the source attribution correct for earlier historical imports too.
    cursor.execute(
        """
        UPDATE records
        SET agency_name = ?, agency_source = 'billings_arcgis', agency_confidence = 1.0
        WHERE blotter_id IN (
            SELECT id FROM blotters WHERE source_type = 'billings_incident_reports'
        )
        """,
        (dataset.agency_name,),
    )
    conn.commit()
    return blotter_id


def ingest_dataset(dataset: DatasetConfig, days_back: int, dry_run: bool = False) -> tuple[int, int, int]:
    features, start, end = _fetch_features(dataset, days_back=days_back)
    rows = _normalise_rows(dataset, features)

    payload_text = json.dumps(
        {
            "dataset": dataset.key,
            "service_url": dataset.service_url,
            "features": [feature.get("attributes") or {} for feature in features],
        },
        sort_keys=True,
        separators=(",", ":"),
    )

    if dry_run:
        print(
            f"{dataset.key}: fetched={len(features)} normalized={len(rows)} "
            f"window={start.isoformat()}..{end.isoformat()}"
        )
        for row in rows[:10]:
            print(
                f"  {row['date']} {row['time']} | {row['incident_type']} | "
                f"{row['cfs_number']} | {row['location']} | {row['details'][:90]}"
            )
        return 0, len(features), len(rows)

    source_document_id = ensure_source_document(
        source_type=dataset.source_type,
        source_sender=dataset.agency_name,
        source_subject=f"{dataset.label} {start.date()} to {end.date()}",
        source_received_at=end.isoformat(),
        filename=f"{dataset.key}-{end.strftime('%Y%m%dT%H%M%SZ')}.json",
        content_sha256=sha256_text(payload_text),
        storage_path=None,
        raw_text=None,
        extraction_method="arcgis_query",
        extraction_warnings=[],
    )
    ingestion_job_id = ensure_ingestion_job(source_document_id)
    if get_ingestion_job_status(source_document_id) == "published":
        logger.info("Skipping already published source document for %s", dataset.key)
        return 0, len(features), 0

    log_pipeline_event(
        ingestion_job_id,
        "extract",
        "ok",
        {"dataset": dataset.key, "feature_count": len(features), "days_back": days_back},
    )
    set_ingestion_job_status(ingestion_job_id, "parsed")

    conn = _connect_db()
    try:
        existing_keys = _load_existing_incident_keys(conn, dataset.county, rows)
        new_rows: list[dict[str, Any]] = []
        skipped_existing = 0
        for row in rows:
            row_keys = incident_keys(row, county=dataset.county)
            if row_keys and row_keys & existing_keys:
                skipped_existing += 1
                continue
            new_rows.append(row)
            existing_keys.update(row_keys)

        if not new_rows:
            log_pipeline_event(
                ingestion_job_id,
                "ingest",
                "ok",
                {"message": "duplicate-skip-all-incidents", "skipped_existing": skipped_existing},
            )
            set_ingestion_job_status(ingestion_job_id, "published", finished=True)
            return 0, len(features), 0

        source_label = f"{dataset.key}-{end.strftime('%Y%m%d%H%M')}"
        blotter_id = _insert_blotter(conn, dataset, new_rows, source_document_id, source_label)
        log_pipeline_event(
            ingestion_job_id,
            "ingest",
            "ok",
            {"blotter_id": blotter_id, "created_records": len(new_rows), "skipped_existing": skipped_existing},
        )
        set_ingestion_job_status(ingestion_job_id, "normalized")
    except Exception as exc:
        conn.rollback()
        increment_ingestion_retry(ingestion_job_id, str(exc))
        set_ingestion_job_status(ingestion_job_id, "failed", last_error=str(exc), finished=True)
        log_pipeline_event(ingestion_job_id, "ingest", "error", {"error": str(exc), "dataset": dataset.key})
        raise
    finally:
        conn.close()

    post_count = _publish_blotter_outputs(
        blotter_id,
        ingestion_job_id=ingestion_job_id,
        label=dataset.label,
    )
    return blotter_id, len(features), post_count


def ingest_blotter(dry_run: bool = False, days_back: int | None = None) -> tuple[int | None, int, int]:
    """Compatibility wrapper kept for the generated Scrapy spider."""
    dataset = DATASETS["crime"]
    window = days_back if days_back is not None else dataset.default_days_back
    blotter_id, fetched, created = ingest_dataset(dataset, days_back=window, dry_run=dry_run)
    return (blotter_id or None), fetched, created


def main() -> int:
    parser = argparse.ArgumentParser(description="Ingest Billings PD incident reports")
    parser.add_argument("--dataset", default="crime", choices=sorted(DATASETS))
    parser.add_argument("--days-back", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dataset = DATASETS[args.dataset]
    days_back = args.days_back if args.days_back is not None else dataset.default_days_back
    blotter_id, fetched, created = ingest_dataset(dataset, days_back=days_back, dry_run=args.dry_run)
    print(f"{dataset.key}: blotter_id={blotter_id} fetched={fetched} created={created}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
