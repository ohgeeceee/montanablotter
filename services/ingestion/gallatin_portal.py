"""
Gallatin County CentralSquare portal ingestor.

Portal: https://portal-mt-gallatin-so.centralsquarecloudgov.com
(public Angular front end; same FastAPI backend the UI uses)

Data paths
----------
GET  /api/portal/warrants/load        active warrant list (paged, ~2,990 rows)
GET  /api/portal/reports/load         published report index (PDF metadata)
GET  /api/portal/reports/open/<id>    the PDF itself

What lands where
----------------
warrants            the existing warrants table, source_slug='gallatin-cs'
portal_reports      one row per published report (archive ledger)
source_documents    the PDF bytes, deduped by sha256
blotters/records    calls-for-service logs parsed into the normal pipeline

Usage:
    MB_DB_PATH=/opt/montanablotter/blotter.db \
      venv/bin/python3 services/ingestion/gallatin_portal.py --all

    # dry run: fetch and parse, write nothing
    ... --all --dry-run

Exit codes: 0 ok, 1 any source failed.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

import requests

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

# Must happen before `import config`: the production DB lives here, while the
# code default is the legacy /root path.
os.environ.setdefault("MB_DB_PATH", "/opt/montanablotter/blotter.db")

import config  # noqa: E402
from core.pipeline_state import ensure_source_document  # noqa: E402
from core.record_dates import canonical_record_values  # noqa: E402
from core.record_times import canonical_record_time_values  # noqa: E402
from services.ingestion.warrants.models import WarrantRecord  # noqa: E402
from services.ingestion.warrants.scraper import (  # noqa: E402
    resolve_stale_warrants,
    upsert_warrants,
)

logger = logging.getLogger("gallatin_portal")

DEFAULT_PORTAL = "https://portal-mt-gallatin-so.centralsquarecloudgov.com"
DEFAULT_COUNTY = "Gallatin"
DEFAULT_AGENCY = "Gallatin County Sheriff's Office"
UPLOAD_DIR = "/opt/montanablotter/uploads/gallatin_reports"
SOURCE_SLUG = "gallatin-cs"
SOURCE_TYPE = "gallatin_report"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CFS_TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")
_CFS_NUMBER_RE = re.compile(r"^CFS\d+-\d+$")
_CFS_DATE_RE = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")
_WARRANT_DATE_RE = re.compile(r"^[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4}")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class PortalClient:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Referer": f"{self.base}/reports",
                "Origin": self.base,
            }
        )
        self._fetch_xsrf()

    def _fetch_xsrf(self) -> None:
        try:
            self.session.get(f"{self.base}/api/portal/config/xsrf_token", timeout=30)
        except requests.RequestException as exc:
            logger.warning("XSRF bootstrap failed for %s: %s", self.base, exc)
        token = self.session.cookies.get("XSRF-TOKEN")
        if token:
            self.session.headers["X-XSRF-TOKEN"] = token
            self.session.headers["X-CSRF-TOKEN"] = token

    def get(self, path: str, params: Optional[dict] = None, timeout: int = 60) -> requests.Response:
        resp = self.session.get(f"{self.base}{path}", params=params, timeout=timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"GET {path} -> HTTP {resp.status_code}: {resp.text[:300]}")
        return resp

    def get_json(self, path: str, params: Optional[dict] = None) -> dict:
        resp = self.get(path, params=params)
        try:
            return resp.json()
        except ValueError as exc:
            raise RuntimeError(f"GET {path} did not return JSON: {resp.text[:300]}") from exc


def _report_params(start: int, count: int) -> dict:
    return {
        "paging": __import__("json").dumps({"start": start, "count": count}),
        "sorting": __import__("json").dumps(
            {"sort_by_column_tag": "report_date", "sort_descending": True}
        ),
        "search": __import__("json").dumps({"column": "", "value": "", "query": ""}),
    }


def _warrant_params(start: int, count: int) -> dict:
    return {
        "paging": __import__("json").dumps({"start": start, "count": count}),
        "sorting": __import__("json").dumps(
            {"sort_by_column_tag": "date_issued", "sort_descending": True}
        ),
    }


def _iso_date(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%a, %d %b %Y %H:%M:%S %Z").date().isoformat()
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def fetch_reports(client: PortalClient, limit: int = 0) -> list[dict]:
    out: list[dict] = []
    start = 0
    while True:
        payload = client.get_json("/api/portal/reports/load", _report_params(start, 100))
        records = payload.get("records") or []
        out.extend(records)
        total = int(payload.get("total_record_count") or 0)
        start += len(records)
        if not records or (total and start >= total) or (limit and len(out) >= limit):
            break
    # De-dupe on request identifier, newest first.
    seen: set[str] = set()
    unique: list[dict] = []
    for row in out:
        key = str(row.get("request_identifier") or "")
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def download_report(client: PortalClient, identifier: str) -> bytes:
    resp = client.session.get(
        f"{client.base}/api/portal/reports/open/{identifier}",
        timeout=180,
        stream=True,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"download {identifier} -> HTTP {resp.status_code}")
    content_type = (resp.headers.get("content-type") or "").lower()
    if "pdf" not in content_type and not resp.content[:4].startswith(b"%PDF"):
        raise RuntimeError(f"download {identifier} -> unexpected content-type {content_type}")
    return resp.content


def _slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:80] or "report"


def _split_words_at_boundaries(words, boundaries):
    """Split words that straddle a column boundary into side-specific pieces.

    PDF text often emits one glyph-run spanning two table cells (e.g.
    ``(46.7LE`` where the location cell ends and the result cell begins).
    Assigning the whole word to one cell silently drops or misplaces text, so
    split on the boundary by character count.
    """
    pieces_out = []
    for word in words:
        pieces = [(float(word["x0"]), float(word["x1"]), word["text"])]
        for boundary in boundaries:
            next_pieces = []
            for x0, x1, text in pieces:
                if x0 < boundary < x1 and text:
                    ratio = (boundary - x0) / (x1 - x0)
                    cut = max(1, min(len(text) - 1, int(round(len(text) * ratio))))
                    next_pieces.append((x0, boundary, text[:cut]))
                    next_pieces.append((boundary, x1, text[cut:]))
                else:
                    next_pieces.append((x0, x1, text))
            pieces = next_pieces
        for x0, x1, text in pieces:
            if text:
                pieces_out.append({"text": text, "x0": x0, "x1": x1, "top": word["top"]})
    return pieces_out


def _clean_cfs_text(value: str) -> str:
    text = re.sub(r"\bTotal\s+Records?\s*:\s*\d+\b", " ", value, flags=re.I)
    text = re.sub(r"\bTotal\s*:\s*\d+\b", " ", text, flags=re.I)
    text = re.sub(r"\bPage\s+\d+\s+of\s+\d+\b", " ", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip(" -")


def parse_cfs_pdf(path: str) -> list[dict]:
    """Parse a Calls-for-Service PDF into row dicts.

    Layout (verified on Bozeman and GCSO PDFs): fixed x-columns for Time,
    Call #, Type of Call, Location and Result, one visual row per call.  The
    GCSO variant adds a leading MM/DD/YY date column.  Words are split at the
    column boundaries so wrapped/overlaps stay attached to the right call.
    """
    import pdfplumber

    boundaries = (290, 465)
    rows: list[dict] = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            words = _split_words_at_boundaries(page.extract_words() or [], boundaries)
            # Some reports put the service date on its own line above the
            # first call; capture it so rows without an inline date still get
            # the right day instead of defaulting to the print date.
            page_default_date = None
            for word in words:
                if _CFS_DATE_RE.match((word.get("text") or "").strip()) and float(word.get("x0") or 0) < 60:
                    page_default_date = word["text"].strip()
                    break
            for word in words:
                text = (word.get("text") or "").strip()
                if not text:
                    continue
                x0 = float(word.get("x0") or 0)
                top = float(word.get("top") or 0)
                if _CFS_TIME_RE.match(text) and x0 < 100:
                    rows.append(
                        {
                            "time": text,
                            "cfs": None,
                            "type": [],
                            "location": [],
                            "result": [],
                            "date": None,
                            "top": top,
                        }
                    )
                    continue
                if not rows:
                    continue
                if _CFS_NUMBER_RE.match(text) and 85 <= x0 <= 165:
                    rows[-1]["cfs"] = text
                elif _CFS_DATE_RE.match(text) and x0 < 60:
                    rows[-1]["date"] = text
                elif x0 < 290:
                    rows[-1]["type"].append(text)
                elif x0 < 465:
                    rows[-1]["location"].append(text)
                else:
                    rows[-1]["result"].append(text)

    out: list[dict] = []
    for row in rows:
        if not row["cfs"]:
            continue
        incident_type = _clean_cfs_text(" ".join(row["type"]))
        location = _clean_cfs_text(" ".join(row["location"]))
        details = _clean_cfs_text(" ".join(row["result"]))
        # Source PDFs occasionally emit a truncated distance plus its unit in
        # the result column ("(46." + "7LE - Documented").  Put the digit back
        # rather than publishing a location with a dangling number.
        m = re.match(r"^(\d)LE\b", details)
        if m and re.search(r"\(\s*[\d.,]+\s*$", location):
            location = location + m.group(1)
            details = details[m.end():]
        if not incident_type:
            continue
        out.append(
            {
                "time": row["time"],
                "cfs_number": row["cfs"],
                "incident_type": incident_type,
                "location": location,
                "details": details,
                "date": row["date"] or page_default_date,
            }
        )
    return out


def _printed_date(path: str) -> Optional[str]:
    import pdfminer.high_level as pdfminer

    text = pdfminer.extract_text(path, maxpages=1) or ""
    match = re.search(r"Printed on\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})", text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%B %d, %Y").date().isoformat()
    except ValueError:
        return None


def _insert_blotter_and_records(
    conn: sqlite3.Connection,
    *,
    county: str,
    agency: str,
    filename: str,
    file_path: str,
    report_date: str,
    rows: list[dict],
    source_document_id: int,
) -> int:
    existing = conn.execute(
        "SELECT id FROM blotters WHERE source_document_id = ? LIMIT 1", (source_document_id,)
    ).fetchone()
    if existing:
        return int(existing["id"])

    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO blotters
            (filename, county, upload_date, incident_count, status, file_path,
             source_type, source_document_id)
        VALUES (?, ?, ?, ?, 'processed', ?, 'pdf', ?)
        """,
        (filename, county, f"{report_date} 00:00:00", len(rows), file_path, source_document_id),
    )
    blotter_id = int(cursor.lastrowid)

    for row in rows:
        stored_date, date_sort, date_status = canonical_record_values(row.get("date") or report_date)
        stored_time, time_sort, time_status = canonical_record_time_values(row.get("time") or "")
        cursor.execute(
            """
            INSERT INTO records
                (blotter_id, cfs_number, date, date_sort, date_parse_status,
                 time_sort, time_parse_status, time, incident_type, incident,
                 location, details, county, officer, agency_name, agency_source,
                 agency_confidence)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                blotter_id,
                row.get("cfs_number") or "",
                stored_date,
                date_sort,
                date_status,
                time_sort,
                time_status,
                stored_time,
                row.get("incident_type") or "",
                row.get("incident_type") or "",
                row.get("location") or "",
                row.get("details") or "",
                county,
                "",
                agency,
                "centralsquare_reports",
                1.0,
            ),
        )
    conn.commit()
    return blotter_id


def ingest_reports(
    client: PortalClient,
    *,
    county: str,
    agency: str,
    portal: str,
    conn: sqlite3.Connection,
    dry_run: bool = False,
) -> dict:
    ensure_gallatin_portal_schema(conn)
    reports = fetch_reports(client)
    stats = {"seen": len(reports), "downloaded": 0, "published": 0, "archived": 0, "skipped": 0, "errors": []}
    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    for item in reports:
        identifier = str(item.get("request_identifier") or "").strip()
        title = (item.get("report_title") or "").strip()
        report_agency = (item.get("agency") or agency).strip()
        report_date = _iso_date(item.get("report_date")) or datetime.now(timezone.utc).date().isoformat()
        if not identifier or not title:
            stats["errors"].append(f"malformed report row: {item!r}")
            continue

        existing = conn.execute(
            "SELECT id, content_sha256, publish_status FROM portal_reports "
            "WHERE portal = ? AND request_identifier = ?",
            (portal, identifier),
        ).fetchone()

        try:
            content = download_report(client, identifier)
        except Exception as exc:  # noqa: BLE001
            logger.error("download failed %s (%s): %s", title, identifier, exc)
            stats["errors"].append(f"{title}: {exc}")
            continue

        digest = hashlib.sha256(content).hexdigest()
        if existing and existing["content_sha256"] == digest:
            conn.execute(
                "UPDATE portal_reports SET last_seen_at = ? WHERE id = ?",
                (run_ts, existing["id"]),
            )
            conn.commit()
            stats["skipped"] += 1
            continue

        if dry_run:
            logger.info("[dry-run] %s | %s | %s | %d bytes", report_date, report_agency, title, len(content))
            stats["downloaded"] += 1
            continue

        os.makedirs(UPLOAD_DIR, exist_ok=True)
        filename = f"{report_date}_{_slug(title)}_{identifier[:8]}.pdf"
        path = os.path.join(UPLOAD_DIR, filename)
        with open(path, "wb") as fh:
            fh.write(content)

        doc_id = ensure_source_document(
            source_type=SOURCE_TYPE,
            content_sha256=digest,
            source_sender=report_agency,
            source_subject=title,
            source_received_at=f"{report_date}T00:00:00+00:00",
            filename=filename,
            storage_path=path,
            extraction_method="portal_pdf",
            extraction_warnings=[],
        )

        parsed = 0
        publish_status = "archived"
        lower = title.lower()
        if "calls for service" in lower:
            try:
                rows = parse_cfs_pdf(path)
            except Exception as exc:  # noqa: BLE001
                logger.error("CFS parse failed %s: %s", title, exc)
                stats["errors"].append(f"parse {title}: {exc}")
                rows = []
            if rows:
                _insert_blotter_and_records(
                    conn,
                    county=county,
                    agency=agency,
                    filename=filename,
                    file_path=path,
                    report_date=report_date,
                    rows=rows,
                    source_document_id=doc_id,
                )
                parsed = len(rows)
                publish_status = "published"
                stats["published"] += 1
            else:
                publish_status = "archived_unparsed"
                stats["errors"].append(f"CFS report produced no rows: {title}")
        else:
            stats["archived"] += 1

        if existing:
            conn.execute(
                """
                UPDATE portal_reports
                   SET report_title = ?, report_date = ?, agency = ?,
                       source_document_id = ?, content_sha256 = ?, parsed_count = ?,
                       publish_status = ?, last_seen_at = ?
                 WHERE id = ?
                """,
                (title, report_date, report_agency, doc_id, digest, parsed, publish_status, run_ts, existing["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO portal_reports
                    (portal, county, agency, report_title, report_date,
                     request_identifier, source_document_id, content_sha256,
                     parsed_count, publish_status, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (portal, county, report_agency, title, report_date, identifier, doc_id,
                 digest, parsed, publish_status, run_ts, run_ts),
            )
        conn.commit()
        stats["downloaded"] += 1
        logger.info("%s | %s | %s | %d rows | %s", report_date, report_agency, title, parsed, publish_status)

    return stats


# ---------------------------------------------------------------------------
# Warrants
# ---------------------------------------------------------------------------

def fetch_warrants(client: PortalClient, limit: int = 0) -> tuple[list[dict], int]:
    out: list[dict] = []
    start = 0
    total = 0
    while True:
        payload = client.get_json("/api/portal/warrants/load", _warrant_params(start, 200))
        records = payload.get("records") or []
        total = int(payload.get("total_record_count") or total)
        out.extend(records)
        start += len(records)
        if not records or (total and start >= total) or (limit and len(out) >= limit):
            break
    return out, total


def _warrant_record_id(name: str, dob: str, charges: str, issued: str) -> str:
    import hashlib

    digest = hashlib.sha1(
        "|".join([name.upper().strip(), dob, charges[:2000], issued]).encode("utf-8")
    ).hexdigest()[:32]
    return f"cs-gallatin:{digest}"


def ingest_warrants(
    client: PortalClient,
    *,
    county: str,
    agency: str,
    conn: sqlite3.Connection,
    dry_run: bool = False,
) -> dict:
    records, total = fetch_warrants(client)
    stats = {"fetched": len(records), "total": total, "new": 0, "updated": 0, "resolved": 0, "errors": []}
    if not records:
        stats["errors"].append("warrant list returned zero rows")
        return stats
    if total and len(records) != total:
        stats["errors"].append(f"incomplete warrant page: got {len(records)} of {total}")
        return stats
    if dry_run:
        logger.info("[dry-run] warrants: %d of %d", len(records), total)
        return stats

    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    active_ids: set[str] = set()
    batch: list[WarrantRecord] = []
    for row in records:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        charges = (row.get("charge") or "").strip()
        issued = _iso_date(row.get("date_issued")) or ""
        dob = (row.get("dob") or "").strip()
        if dob and len(dob) == 5:  # age, not a DOB
            dob = ""
        rid = _warrant_record_id(name, dob, charges, issued)
        active_ids.add(rid)
        batch.append(
            WarrantRecord(
                source_record_id=rid,
                county=county,
                city="",
                person_name=name,
                dob=dob,
                warrant_type="active",
                charges_text=charges,
                issued_by=agency,
                issue_date=issued,
                bond_amount=(row.get("bond_amount") or "").strip(),
                bond_type="",
                status="active",
                source_url=f"{client.base}/warrants",
            )
        )

    new_count, updated_count = upsert_warrants(conn, batch, run_ts, source_slug=SOURCE_SLUG)
    stats["new"] = new_count
    stats["updated"] = updated_count
    stats["resolved"] = resolve_stale_warrants(
        conn, county, active_ids, run_ts, source_slug=SOURCE_SLUG
    )
    logger.info(
        "warrants: fetched=%d total=%d new=%d updated=%d resolved=%d",
        len(records), total, new_count, updated_count, stats["resolved"],
    )
    return stats


# ---------------------------------------------------------------------------
# Schema / CLI
# ---------------------------------------------------------------------------

def ensure_gallatin_portal_schema(conn: sqlite3.Connection) -> None:
    """Create the portal_reports ledger.

    Normally delegates to init_db.py so the DDL stays canonical.  The inline
    fallback keeps this collector working if init_db.py is ever reverted by a
    deploy that predates the table.
    """
    try:
        from init_db import ensure_gallatin_portal_schema as _schema

        _schema(conn)
        return
    except Exception:  # noqa: BLE001
        pass
    conn.execute(
        '''
        CREATE TABLE IF NOT EXISTS portal_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            portal TEXT NOT NULL,
            county TEXT NOT NULL,
            agency TEXT NOT NULL,
            report_title TEXT NOT NULL,
            report_date TEXT,
            request_identifier TEXT NOT NULL,
            source_document_id INTEGER,
            content_sha256 TEXT,
            parsed_count INTEGER NOT NULL DEFAULT 0,
            publish_status TEXT NOT NULL DEFAULT 'archived',
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            UNIQUE(portal, request_identifier)
        )
        '''
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_portal_reports_portal_date '
        'ON portal_reports(portal, report_date)'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_portal_reports_doc '
        'ON portal_reports(source_document_id)'
    )
    conn.commit()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest Gallatin County CentralSquare portal data")
    parser.add_argument("--portal", default=DEFAULT_PORTAL)
    parser.add_argument("--county", default=DEFAULT_COUNTY)
    parser.add_argument("--agency", default=DEFAULT_AGENCY)
    parser.add_argument("--reports", action="store_true")
    parser.add_argument("--warrants", action="store_true")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0, help="max reports/warrants to process (0 = all)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if not (args.reports or args.warrants or args.all):
        args.all = True

    conn = sqlite3.connect(config.DB_PATH, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    client = PortalClient(args.portal)
    errors: list[str] = []
    try:
        if args.reports or args.all:
            stats = ingest_reports(
                client, county=args.county, agency=args.agency,
                portal=urlparse(args.portal).hostname or args.portal,
                conn=conn, dry_run=args.dry_run,
            )
            errors.extend(stats["errors"])
        if args.warrants or args.all:
            stats = ingest_warrants(
                client, county=args.county, agency=args.agency,
                conn=conn, dry_run=args.dry_run,
            )
            errors.extend(stats["errors"])
    finally:
        conn.close()

    if errors:
        for err in errors:
            logger.error("ERROR: %s", err)
        return 1
    logger.info("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())