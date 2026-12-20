"""Poll ephemeral county PDF sources and extract what they publish.

Many small counties publish daily/weekly PDFs to WordPress media libraries or
DocumentCenter portals and then remove them after a short retention window
(weekly police logs often disappear after seven days).  This module:

1. discovers the current batch of PDFs from a WordPress REST media query or a
   DocumentCenter listing page;
2. checks each URL with HEAD (ETag/Last-Modified) before downloading, so an
   unchanged file is never re-fetched;
3. falls back to a SHA-256 comparison when validators are absent or change;
4. stores each unique version in ``ephemeral_artifacts`` with first/last seen
   and an expiry hint derived from the source's retention policy;
5. extracts structured data — coordinate-based table parsing for Roosevelt
   County rosters, the existing blotter parser for Whitefish logs — and writes
   it through the normal ingestion paths.

Run manually:
    python -m services.ingestion.ephemeral_poller --source roosevelt --dry-run
    python -m services.ingestion.ephemeral_poller --source all

The cron entry in ``crontab.txt`` runs the Roosevelt roster once per day and
the Whitefish log sweep once per day; the existing Whitefish job remains in
place as a faster safety net.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import sqlite3
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlsplit

import requests

import config
from core.pipeline_state import (
    ensure_ingestion_job,
    ensure_source_document,
    get_ingestion_job_status,
    sha256_bytes,
)
from services.blotter.processor import process_new_blotter
from services.ingestion.extractors.roosevelt_roster import RosterParseResult, parse_roster_pdf
# Private sync helpers are reused deliberately so ephemeral rosters follow the
# same upsert/release rules as the scheduled jail-booking job.
from services.ingestion.jail_bookings import _connect_db, _sync_records
from services.ingestion.models import JailBookingRecord

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com)"
MIN_PDF_BYTES = 1024
SUCCESS_STATUSES = frozenset({"synced", "published", "duplicate", "archived"})
UTC = timezone.utc


# ---------------------------------------------------------------------------
# Source definitions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceSpec:
    key: str
    name: str
    strategy: str  # "wordpress_media" | "document_center"
    extractor: str  # "roosevelt_roster" | "whitefish_blotter"
    listing_url: str = ""
    base_url: str = ""
    search: str = ""
    filename_pattern: str = ""
    county_slug: str = ""
    retention_days: int = 30
    max_candidates: int = 10
    # Roster PDFs are snapshots of the current population, not independent
    # incident feeds: syncing an old snapshot would mark newer inmates as
    # released. Only the newest published PDF is synced; older ones are
    # archived in the ledger for audit/recovery.
    sync_only_latest: bool = False


SOURCES: dict[str, SourceSpec] = {
    "roosevelt": SourceSpec(
        key="roosevelt-roster",
        name="Roosevelt County jail roster (WordPress media)",
        strategy="wordpress_media",
        extractor="roosevelt_roster",
        base_url="https://www.rooseveltcountymt.gov",
        search="CURRENT-INMATES-CHARGES",
        filename_pattern=r"CURRENT-INMATES-CHARGES",
        county_slug="roosevelt",
        retention_days=30,
        max_candidates=10,
        sync_only_latest=True,
    ),
    "whitefish": SourceSpec(
        key="whitefish-blotter",
        name="Whitefish PD calls-for-service logs (DocumentCenter)",
        strategy="document_center",
        extractor="whitefish_blotter",
        listing_url="https://www.cityofwhitefish.gov/688/Police-Blotter",
        retention_days=7,
        max_candidates=12,
    ),
}


@dataclass(frozen=True)
class Candidate:
    url: str
    label: str
    published_at: str | None = None
    doc_id: int | None = None


@dataclass
class PollStats:
    source: str
    discovered: int = 0
    selected: int = 0
    unchanged: int = 0
    downloaded: int = 0
    extracted: int = 0
    archived: int = 0
    synced: int = 0
    duplicates: int = 0
    skipped_missing: int = 0
    failed: int = 0
    details: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        data = asdict(self)
        data["details"] = self.details
        return data


# ---------------------------------------------------------------------------
# Ledger schema
# ---------------------------------------------------------------------------


def ensure_ledger(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ephemeral_artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_key TEXT NOT NULL,
            source_url TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            etag TEXT,
            last_modified TEXT,
            filename TEXT,
            storage_path TEXT,
            bytes INTEGER,
            pdf_pages INTEGER,
            record_count INTEGER,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            expires_at TEXT,
            extraction_method TEXT,
            status TEXT NOT NULL DEFAULT 'new',
            last_error TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE(source_key, source_url)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ephemeral_artifacts_source "
        "ON ephemeral_artifacts(source_key, last_seen_at)"
    )
    conn.commit()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _expires(retention_days: int) -> str:
    return (datetime.now(UTC) + timedelta(days=retention_days)).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _discover_wordpress(spec: SourceSpec, session: requests.Session) -> list[Candidate]:
    endpoint = spec.base_url.rstrip("/") + "/wp-json/wp/v2/media"
    params = {
        "search": spec.search,
        "per_page": str(spec.max_candidates),
        "orderby": "date",
        "order": "desc",
        "_fields": "id,source_url,slug,date,mime_type",
    }
    response = session.get(endpoint, params=params, timeout=45)
    response.raise_for_status()
    candidates: list[Candidate] = []
    for item in response.json():
        mime = str(item.get("mime_type") or "")
        if not mime.startswith("application/pdf"):
            continue
        url = str(item.get("source_url") or "")
        if not url:
            continue
        if spec.filename_pattern and not re.search(spec.filename_pattern, url, re.IGNORECASE):
            continue
        candidates.append(
            Candidate(
                url=url,
                label=os.path.basename(urlsplit(url).path) or url,
                published_at=item.get("date"),
                doc_id=item.get("id"),
            )
        )
    candidates.sort(key=lambda c: c.published_at or "", reverse=True)
    return candidates


def _fallback_label_date(label: str) -> datetime | None:
    """Parse labels such as ``12-10-LOG`` that the generic parser ignores."""
    match = re.search(r"(?<!\d)(\d{1,2})-(\d{1,2})(?!\d)", label or "")
    if not match:
        return None
    month, day = int(match.group(1)), int(match.group(2))
    now = datetime.now(UTC)
    year = now.year
    try:
        candidate = datetime(year, month, day, tzinfo=UTC)
    except ValueError:
        return None
    if candidate > now + timedelta(days=40):
        try:
            candidate = candidate.replace(year=year - 1)
        except ValueError:
            return None
    return candidate


def _discover_document_center(spec: SourceSpec, session: requests.Session) -> list[Candidate]:
    # Reuse the tested Whitefish link collector/date parser: the DocumentCenter
    # page uses the same /View/{id}/{slug} pattern and dated labels.
    from services.ingestion.fetchers.whitefish import (
        _extract_links,
        _select_recent_links,
    )

    page = session.get(spec.listing_url, timeout=45)
    page.raise_for_status()
    links = _extract_links(page.text)
    selected = _select_recent_links(links, spec.max_candidates)
    cutoff = datetime.now(UTC) - timedelta(days=spec.retention_days * 4)
    candidates: list[Candidate] = []
    for link in selected:
        published = _fallback_label_date(link.label) or link.parsed_date
        if published and published < cutoff:
            # The listing still links archives the portal has already removed;
            # they return 404 and only add noise.
            continue
        candidates.append(
            Candidate(
                url=link.document_url,
                label=link.label,
                published_at=published.isoformat() if published else None,
                doc_id=link.doc_id,
            )
        )
    return candidates


def discover(spec: SourceSpec, session: requests.Session) -> list[Candidate]:
    if spec.strategy == "wordpress_media":
        return _discover_wordpress(spec, session)
    if spec.strategy == "document_center":
        return _discover_document_center(spec, session)
    raise RuntimeError(f"unknown discovery strategy: {spec.strategy}")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/pdf,text/html,application/xhtml+xml,*/*;q=0.8",
        }
    )
    return session


def _validate_headers(response: requests.Response) -> dict:
    response.raise_for_status()
    return dict(response.headers)


def _head(session: requests.Session, url: str) -> dict:
    try:
        response = session.head(url, timeout=30, allow_redirects=True)
        if response.status_code < 400:
            return dict(response.headers)
    except requests.RequestException:
        pass
    # Some servers reject HEAD; issue a ranged GET and keep the validators.
    response = session.get(url, timeout=30, headers={"Range": "bytes=0-1023"}, stream=True)
    try:
        response.raise_for_status()
        return dict(response.headers)
    finally:
        response.close()


def _filename_for(spec: SourceSpec, candidate: Candidate) -> str:
    name = os.path.basename(urlsplit(candidate.url).path) or f"{spec.key}.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-") or f"{spec.key}.pdf"
    return f"{spec.key}__{name}"


def _write_atomic(path: str, payload: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Extraction / ingestion
# ---------------------------------------------------------------------------


def _record_from_row(row, url: str) -> JailBookingRecord:
    name = row.person_name
    # Keep the same source_record_id convention as the existing Roosevelt
    # adapter so updates land on the current rows instead of duplicating them.
    key = "roosevelt:" + name.lower().replace(" ", "-")
    return JailBookingRecord(
        source_record_id=key,
        person_name=name,
        age=row.age,
        booking_number="",
        booking_at=row.booking_at,
        charges_summary=row.charges
        or "Official Roosevelt County current inmates and charges report.",
        source_url=url,
    )


def _ingest_roster(
    spec: SourceSpec,
    source: bytes | str,
    url: str,
    dry_run: bool,
) -> RosterParseResult:
    result = parse_roster_pdf(source)
    logger.info(
        "%s: parsed %s/%s rows from %s",
        spec.key,
        result.parsed_total,
        result.claimed_total or "?",
        url,
    )
    if result.parsed_total == 0:
        raise RuntimeError("roster parser produced zero rows")
    if result.claimed_total and result.parsed_total < result.claimed_total * 0.8:
        raise RuntimeError(
            f"roster parser produced {result.parsed_total} rows; "
            f"the PDF reports {result.claimed_total}"
        )
    if dry_run:
        return result

    records = [_record_from_row(row, url) for row in result.rows]
    conn = _connect_db()
    try:
        source_row = conn.execute(
            "SELECT * FROM jail_booking_sources WHERE county_slug = ?",
            (spec.county_slug,),
        ).fetchone()
        if source_row is None:
            raise RuntimeError(f"jail_booking_sources row missing for {spec.county_slug}")
        stats = _sync_records(conn, source_row, records, dry_run=False)
        conn.execute(
            """
            UPDATE jail_booking_sources
               SET last_checked_at = ?,
                   last_success_at = ?,
                   latest_error = '',
                   notes = ?
             WHERE id = ?
            """,
            (
                _now(),
                _now(),
                f"Fetched {len(records)} records from {source_row['county_name']}.",
                source_row["id"],
            ),
        )
        conn.commit()
        logger.info(
            "%s: jail sync new=%s updated=%s missing=%s",
            spec.key,
            stats.new_count,
            stats.updated_count,
            stats.missing_count,
        )
    finally:
        conn.close()
    return result


def _ingest_blotter(
    spec: SourceSpec,
    path: str,
    label: str,
    url: str,
    digest: str,
) -> Optional[int]:
    filename = os.path.basename(path)
    source_document_id = ensure_source_document(
        source_type="whitefish_pdf",
        source_sender="City of Whitefish Police Department",
        source_subject=f"Whitefish Police Blotter {label}",
        source_received_at=_now(),
        filename=filename,
        content_sha256=digest,
        storage_path=path,
        raw_text=None,
        extraction_method="ephemeral_web_download",
        extraction_warnings=[],
    )
    job_id = ensure_ingestion_job(source_document_id)
    if get_ingestion_job_status(source_document_id) == "published":
        return None
    return process_new_blotter(
        path,
        county="Flathead",
        source_document_id=source_document_id,
        ingestion_job_id=job_id,
    )


def _count_pages(source: bytes) -> int:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(source)) as pdf:
        return len(pdf.pages)


# ---------------------------------------------------------------------------
# Ledger writes
# ---------------------------------------------------------------------------


def _upsert_artifact(
    conn: sqlite3.Connection,
    spec: SourceSpec,
    candidate: Candidate,
    *,
    digest: str,
    headers: dict,
    path: str | None,
    size: int | None,
    pdf_pages: int | None,
    record_count: int | None,
    status: str,
    extraction_method: str,
    error: str | None = None,
    metadata: dict | None = None,
) -> None:
    now = _now()
    expires = _expires(spec.retention_days)
    filename = os.path.basename(path) if path else None
    conn.execute(
        """
        INSERT INTO ephemeral_artifacts (
            source_key, source_url, content_sha256, etag, last_modified, filename,
            storage_path, bytes, pdf_pages, record_count, first_seen_at, last_seen_at,
            expires_at, extraction_method, status, last_error, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_key, source_url) DO UPDATE SET
            content_sha256 = excluded.content_sha256,
            etag = excluded.etag,
            last_modified = excluded.last_modified,
            filename = COALESCE(excluded.filename, ephemeral_artifacts.filename),
            storage_path = COALESCE(excluded.storage_path, ephemeral_artifacts.storage_path),
            bytes = COALESCE(excluded.bytes, ephemeral_artifacts.bytes),
            pdf_pages = COALESCE(excluded.pdf_pages, ephemeral_artifacts.pdf_pages),
            record_count = COALESCE(excluded.record_count, ephemeral_artifacts.record_count),
            first_seen_at = CASE
                WHEN ephemeral_artifacts.first_seen_at IS NULL OR ephemeral_artifacts.first_seen_at = ''
                THEN excluded.first_seen_at
                ELSE ephemeral_artifacts.first_seen_at
            END,
            last_seen_at = excluded.last_seen_at,
            expires_at = excluded.expires_at,
            extraction_method = COALESCE(
                excluded.extraction_method, ephemeral_artifacts.extraction_method
            ),
            status = excluded.status,
            last_error = excluded.last_error,
            metadata_json = excluded.metadata_json
        """,
        (
            spec.key,
            candidate.url,
            digest,
            headers.get("ETag"),
            headers.get("Last-Modified"),
            filename,
            path,
            size,
            pdf_pages,
            record_count,
            now,
            now,
            expires,
            extraction_method,
            status,
            error,
            json.dumps(metadata or {}),
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------


def poll_source(
    spec: SourceSpec,
    *,
    dry_run: bool = False,
    max_candidates: int | None = None,
) -> PollStats:
    ledger_conn = _connect_db()
    try:
        ensure_ledger(ledger_conn)
    finally:
        ledger_conn.close()
    session = _session()
    candidates = discover(spec, session)
    stats = PollStats(source=spec.key, discovered=len(candidates))
    selected = candidates[: max_candidates or spec.max_candidates]
    stats.selected = len(selected)

    for candidate in selected:
        label = candidate.label or candidate.url
        try:
            headers = _head(session, candidate.url)
            etag = headers.get("ETag")
            last_modified = headers.get("Last-Modified")

            conn = _connect_db()
            try:
                row = conn.execute(
                    "SELECT * FROM ephemeral_artifacts WHERE source_key = ? AND source_url = ?",
                    (spec.key, candidate.url),
                ).fetchone()
            finally:
                conn.close()

            if (
                row is not None
                and row["status"] in SUCCESS_STATUSES
                and row["etag"] == etag
                and row["last_modified"] == last_modified
                and row["storage_path"]
                and os.path.exists(row["storage_path"])
            ):
                conn = _connect_db()
                try:
                    _upsert_artifact(
                        conn,
                        spec,
                        candidate,
                        digest=row["content_sha256"],
                        headers=headers,
                        path=row["storage_path"],
                        size=row["bytes"],
                        pdf_pages=row["pdf_pages"],
                        record_count=row["record_count"],
                        status=row["status"],
                        extraction_method=row["extraction_method"] or "unknown",
                    )
                finally:
                    conn.close()
                stats.unchanged += 1
                logger.info("Unchanged (validators): %s", label)
                continue

            response = session.get(candidate.url, timeout=60)
            response.raise_for_status()
            payload = response.content
            if len(payload) < MIN_PDF_BYTES:
                raise RuntimeError(f"response too small ({len(payload)} bytes)")
            digest = sha256_bytes(payload)

            if row is not None and row["content_sha256"] == digest and row["status"] in SUCCESS_STATUSES:
                conn = _connect_db()
                try:
                    _upsert_artifact(
                        conn,
                        spec,
                        candidate,
                        digest=digest,
                        headers=headers,
                        path=row["storage_path"],
                        size=row["bytes"],
                        pdf_pages=row["pdf_pages"],
                        record_count=row["record_count"],
                        status=row["status"],
                        extraction_method=row["extraction_method"] or "unknown",
                    )
                finally:
                    conn.close()
                stats.unchanged += 1
                logger.info("Unchanged (sha256): %s", label)
                continue

            if dry_run:
                if spec.extractor == "roosevelt_roster":
                    result = parse_roster_pdf(io.BytesIO(payload))
                    logger.info(
                        "[dry-run] %s: %s rows (claimed %s)",
                        label,
                        result.parsed_total,
                        result.claimed_total,
                    )
                    stats.extracted += 1
                    stats.details.append(
                        {"url": candidate.url, "label": label, "rows": result.parsed_total,
                         "claimed": result.claimed_total, "warnings": result.warnings}
                    )
                else:
                    pages = _count_pages(payload)
                    logger.info("[dry-run] %s: %d-page PDF", label, pages)
                    stats.extracted += 1
                    stats.details.append({"url": candidate.url, "label": label, "pages": pages})
                continue

            filename = _filename_for(spec, candidate)
            path = os.path.join(config.UPLOAD_DIR, spec.key, filename)
            _write_atomic(path, payload)

            if spec.sync_only_latest and candidate is not selected[0]:
                try:
                    result = parse_roster_pdf(path)
                    record_count = result.parsed_total
                    pdf_pages = result.page_count
                    warnings = result.warnings
                except Exception as exc:
                    logger.warning("Archived %s without parsing: %s", label, exc)
                    record_count = None
                    pdf_pages = None
                    warnings = [str(exc)]
                conn = _connect_db()
                try:
                    _upsert_artifact(
                        conn,
                        spec,
                        candidate,
                        digest=digest,
                        headers=headers,
                        path=path,
                        size=len(payload),
                        pdf_pages=pdf_pages,
                        record_count=record_count,
                        status="archived",
                        extraction_method="roosevelt_roster_coordinate_table",
                        metadata={"warnings": warnings, "synced": False},
                    )
                finally:
                    conn.close()
                stats.downloaded += 1
                stats.extracted += 1
                stats.archived += 1
                logger.info(
                    "Archived %s (%s rows, not synced)",
                    label,
                    record_count if record_count is not None else "unparsed",
                )
                continue

            if spec.extractor == "roosevelt_roster":
                result = _ingest_roster(spec, path, candidate.url, dry_run=False)
                conn = _connect_db()
                try:
                    _upsert_artifact(
                        conn,
                        spec,
                        candidate,
                        digest=digest,
                        headers=headers,
                        path=path,
                        size=len(payload),
                        pdf_pages=result.page_count,
                        record_count=result.parsed_total,
                        status="synced",
                        extraction_method="roosevelt_roster_coordinate_table",
                        metadata={"warnings": result.warnings},
                    )
                finally:
                    conn.close()
                stats.synced += 1
            else:
                blotter_id = _ingest_blotter(
                    spec, path, label, candidate.url, digest
                )
                conn = _connect_db()
                try:
                    _upsert_artifact(
                        conn,
                        spec,
                        candidate,
                        digest=digest,
                        headers=headers,
                        path=path,
                        size=len(payload),
                        pdf_pages=None,
                        record_count=None,
                        status="published" if blotter_id else "duplicate",
                        extraction_method="blotter_parser",
                        metadata={"blotter_id": blotter_id},
                    )
                finally:
                    conn.close()
                if blotter_id:
                    stats.synced += 1
                else:
                    stats.duplicates += 1

            stats.downloaded += 1
            stats.extracted += 1
            logger.info("Ingested %s -> %s", label, path)
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code == 404:
                stats.skipped_missing += 1
                logger.warning("Missing (404): %s", label)
                continue
            stats.failed += 1
            logger.exception("Failed: %s", label)
        except Exception as exc:
            stats.failed += 1
            logger.exception("Failed: %s", label)
            try:
                conn = _connect_db()
                try:
                    row = conn.execute(
                        "SELECT content_sha256, storage_path, bytes, pdf_pages, record_count, extraction_method "
                        "FROM ephemeral_artifacts WHERE source_key = ? AND source_url = ?",
                        (spec.key, candidate.url),
                    ).fetchone()
                    _upsert_artifact(
                        conn,
                        spec,
                        candidate,
                        digest=row["content_sha256"] if row is not None else sha256_bytes(b""),
                        headers={},
                        path=row["storage_path"] if row is not None else None,
                        size=row["bytes"] if row is not None else None,
                        pdf_pages=row["pdf_pages"] if row is not None else None,
                        record_count=row["record_count"] if row is not None else None,
                        status="failed",
                        extraction_method=row["extraction_method"] if row is not None else spec.extractor,
                        error=str(exc)[:1000],
                    )
                finally:
                    conn.close()
            except Exception:  # pragma: no cover - best effort
                logger.debug("Could not record failure for %s", label, exc_info=True)

    return stats


def report_expired(limit: int = 50) -> int:
    conn = _connect_db()
    try:
        rows = conn.execute(
            """
            SELECT source_key, filename, first_seen_at, last_seen_at, expires_at, status
            FROM ephemeral_artifacts
            WHERE expires_at IS NOT NULL AND expires_at < ?
            ORDER BY expires_at
            LIMIT ?
            """,
            (_now(), limit),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        print("No expired ephemeral artifacts.")
        return 0
    print(f"Expired ephemeral artifacts ({len(rows)}):")
    for row in rows:
        print(
            f"  {row['source_key']:24} {row['filename'] or '-':60} "
            f"last_seen={row['last_seen_at']} expires={row['expires_at']} status={row['status']}"
        )
    return len(rows)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Poll ephemeral county PDFs and ingest extracted records."
    )
    parser.add_argument(
        "--source",
        default="all",
        choices=["all", "roosevelt", "whitefish"],
        help="Source to poll (default: all)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Download/parse without writing records")
    parser.add_argument("--max-candidates", type=int, default=None, help="Override max candidates per source")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable summary")
    parser.add_argument(
        "--report-expired",
        action="store_true",
        help="List artifacts past their retention window and exit",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _parse_args(argv)

    if args.report_expired:
        return 0 if report_expired() >= 0 else 1

    keys = list(SOURCES) if args.source == "all" else [args.source]
    results: list[dict] = []
    for key in keys:
        spec = SOURCES[key]
        logger.info("Polling %s (%s)", spec.name, spec.key)
        try:
            stats = poll_source(
                spec,
                dry_run=args.dry_run,
                max_candidates=args.max_candidates,
            )
        except Exception as exc:
            logger.exception("Source failed: %s", spec.key)
            stats = PollStats(source=spec.key, failed=1)
            stats.details.append({"error": str(exc)[:1000]})
        results.append(stats.as_dict())
        if not args.json:
            print(
                f"{spec.key}: discovered={stats.discovered} selected={stats.selected} "
                f"unchanged={stats.unchanged} downloaded={stats.downloaded} "
                f"extracted={stats.extracted} archived={stats.archived} "
                f"synced={stats.synced} "
                f"duplicates={stats.duplicates} missing={stats.skipped_missing} "
                f"failed={stats.failed}"
            )

    if args.json:
        print(json.dumps(results, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())