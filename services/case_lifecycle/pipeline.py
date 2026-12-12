"""Build case lifecycles from jail bookings and criminal court cases.

The pipeline is intentionally narrow: it only considers criminal cases with a
defendant name and jail bookings with a person name. Every candidate is scored
by ``services.case_lifecycle.matcher``; only high-confidence bookings become
public links, while medium/low matches stay in the review queue.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any

from core.schema_guard import schema_bootstrap_once

from .matcher import match_booking_to_case
from .schema import SCHEMA
from .identity import split_person_name


@schema_bootstrap_once
def ensure_case_lifecycle_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _upsert_link(
    conn: sqlite3.Connection,
    case_id: int,
    booking_id: int | None,
    confidence: str,
    score: int,
    reasons: str,
    status: str,
) -> None:
    conn.execute(
        """
        INSERT INTO case_lifecycle_links
            (case_id, booking_id, offender_id, confidence, score, reasons, status, created_at, updated_at)
        VALUES (?, ?, NULL, ?, ?, ?, ?, datetime('now'), datetime('now'))
        ON CONFLICT(case_id, booking_id) DO UPDATE SET
            confidence = excluded.confidence,
            score = excluded.score,
            reasons = excluded.reasons,
            status = excluded.status,
            updated_at = datetime('now')
        """,
        (case_id, booking_id, confidence, score, reasons, status),
    )


def _event_exists(
    conn: sqlite3.Connection,
    case_id: int,
    event_type: str,
    source_type: str,
    source_id: str,
) -> bool:
    return conn.execute(
        """
        SELECT 1 FROM case_lifecycle_events
        WHERE case_id = ? AND event_type = ? AND source_type = ? AND source_id = ?
        """,
        (case_id, event_type, source_type, source_id),
    ).fetchone() is not None


def _add_event(
    conn: sqlite3.Connection,
    case_id: int,
    event_type: str,
    event_date: str | None,
    event_title: str,
    source_type: str,
    source_id: str,
    details: str | None = None,
    confidence: str = "high",
) -> None:
    if _event_exists(conn, case_id, event_type, source_type, source_id):
        return
    conn.execute(
        """
        INSERT INTO case_lifecycle_events
            (case_id, event_type, event_date, event_title, source_type, source_id,
             confidence, details, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """,
        (case_id, event_type, event_date, event_title, source_type, source_id,
         confidence, (details or "")[:4000]),
    )


def _ensure_case_events(conn: sqlite3.Connection, case: dict, booking: dict | None = None,
                        offender: dict | None = None) -> None:
    case_id = int(case["id"])
    _add_event(
        conn,
        case_id,
        "filing",
        case.get("filed_date"),
        f"Filed: {case.get('case_number') or 'case'}",
        "court_case",
        str(case_id),
        f"{case.get('original_court') or ''} {case.get('original_case_number') or ''}".strip(),
    )
    if case.get("disposition"):
        _add_event(
            conn,
            case_id,
            "disposition",
            case.get("sentence_date") or case.get("filed_date"),
            f"Appeal disposition: {case['disposition']}",
            "court_case",
            str(case_id),
            case.get("sentence_text") or case.get("charges_text"),
        )
    if booking:
        _add_event(
            conn,
            case_id,
            "booking",
            booking.get("booking_at"),
            f"Booking: {booking.get('county_name') or 'county'} County",
            "jail_booking",
            str(booking.get("id")),
            booking.get("charges_summary") or booking.get("booking_number"),
        )
    if offender:
        _add_event(
            conn,
            case_id,
            "doc_status",
            offender.get("release_date") or offender.get("sentence_date"),
            f"DOC status: {offender.get('doc_id') or 'offender'}",
            "doc_offender",
            str(offender.get("doc_id")),
            f"{offender.get('status') or ''} {offender.get('facility') or ''}".strip(),
        )


def build_case_lifecycles(
    conn: sqlite3.Connection,
    include_review: bool = False,
    dry_run: bool = False,
) -> dict[str, int]:
    """Score all criminal cases against all bookings and store links.

    ``include_review=False`` still stores medium-confidence review candidates
    (they are useful for human review) but skips low-confidence name-only
    noise. Set it true to retain low-confidence candidates too.
    """
    ensure_case_lifecycle_schema(conn)
    cases = _rows(
        conn,
        """
        SELECT id, case_number, defendant_name, is_criminal, charges_text,
               original_court, original_case_number, filed_date, disposition,
               sentence_date, sentence_text, source_url
        FROM court_cases
        WHERE is_criminal = 1 AND COALESCE(defendant_name, '') <> ''
        """,
    )
    bookings = _rows(
        conn,
        """
        SELECT id, person_name, county_name, booking_at, booking_number,
               charges_summary, date_of_birth, source_url
        FROM jail_bookings
        WHERE COALESCE(person_name, '') <> ''
        """,
    )

    by_last: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for booking in bookings:
        last = split_person_name(booking.get("person_name"))["last"]
        if last:
            by_last[last].append(booking)

    stats = {
        "cases": len(cases),
        "bookings": len(bookings),
        "candidates": 0,
        "verified": 0,
        "review": 0,
        "low_skipped": 0,
        "links": 0,
    }

    for case in cases:
        case_last = split_person_name(case.get("defendant_name"))["last"]
        if not case_last:
            continue
        for booking in by_last.get(case_last, []):
            result = match_booking_to_case(booking, case)
            confidence = result["confidence"]
            if confidence == "none":
                continue
            stats["candidates"] += 1
            if confidence == "low" and not include_review:
                stats["low_skipped"] += 1
                continue

            status = "verified" if confidence == "high" else "review"
            stats["links"] += 1
            if status == "verified":
                stats["verified"] += 1
            else:
                stats["review"] += 1

            if dry_run:
                continue

            _upsert_link(
                conn,
                int(case["id"]),
                int(booking["id"]),
                confidence,
                int(result["score"]),
                "; ".join(result["reasons"]),
                status,
            )

    if dry_run:
        conn.rollback()
        return stats

    for link in _rows(
        conn,
        """
        SELECT l.*, c.*, b.person_name AS booking_person_name, b.county_name AS booking_county,
               b.booking_at AS booking_booking_at, b.charges_summary AS booking_charges,
               o.doc_id, o.status AS offender_status, o.release_date AS offender_release_date
        FROM case_lifecycle_links l
        JOIN court_cases c ON c.id = l.case_id
        LEFT JOIN jail_bookings b ON b.id = l.booking_id
        LEFT JOIN doc_offenders o ON o.id = l.offender_id
        WHERE l.status = 'verified'
        """,
    ):
        booking = None
        if link.get("booking_id"):
            booking = {
                "id": link.get("booking_id"),
                "county_name": link.get("booking_county"),
                "booking_at": link.get("booking_booking_at"),
                "charges_summary": link.get("booking_charges"),
            }
        offender = None
        if link.get("offender_id"):
            offender = {
                "doc_id": link.get("doc_id"),
                "status": link.get("offender_status"),
                "release_date": link.get("offender_release_date"),
            }
        _ensure_case_events(conn, link, booking=booking, offender=offender)

    conn.commit()
    return stats


def case_lifecycle_index_context(conn: sqlite3.Connection) -> dict[str, Any]:
    ensure_case_lifecycle_schema(conn)
    verified = _rows(
        conn,
        """
        SELECT l.id AS link_id, l.case_id, l.confidence, l.score, l.reasons,
               c.case_number, c.defendant_name, c.disposition, c.charges_text,
               c.original_court, c.original_case_number, c.filed_date, c.source_url,
               b.person_name AS booking_person_name, b.county_name AS booking_county,
               b.booking_at, b.booking_number, b.source_url AS booking_source_url,
               o.doc_id, o.status AS offender_status, o.release_date
        FROM case_lifecycle_links l
        JOIN court_cases c ON c.id = l.case_id
        LEFT JOIN jail_bookings b ON b.id = l.booking_id
        LEFT JOIN doc_offenders o ON o.id = l.offender_id
        WHERE l.status = 'verified'
        ORDER BY COALESCE(c.filed_date, '') DESC, c.case_number
        """,
    )
    unlinked = _rows(
        conn,
        """
        SELECT c.id, c.case_number, c.defendant_name, c.disposition, c.charges_text,
               c.original_court, c.original_case_number, c.filed_date, c.source_url,
               EXISTS (
                   SELECT 1 FROM case_lifecycle_links l
                   WHERE l.case_id = c.id AND l.status = 'review'
               ) AS has_review
        FROM court_cases c
        WHERE c.is_criminal = 1
          AND NOT EXISTS (
              SELECT 1 FROM case_lifecycle_links l
              WHERE l.case_id = c.id AND l.status = 'verified'
          )
        ORDER BY COALESCE(c.filed_date, '') DESC, c.case_number
        LIMIT 200
        """,
    )
    coverage = {
        "criminal_cases": _rows(conn, "SELECT COUNT(*) AS n FROM court_cases WHERE is_criminal = 1")[0]["n"],
        "bookings": _rows(conn, "SELECT COUNT(*) AS n FROM jail_bookings")[0]["n"],
        "verified_links": len(verified),
        "review_links": _rows(
            conn, "SELECT COUNT(*) AS n FROM case_lifecycle_links WHERE status = 'review'"
        )[0]["n"],
        "offenders": _rows(conn, "SELECT COUNT(*) AS n FROM doc_offenders")[0]["n"],
        "verified_cases": len({row["case_id"] for row in verified}),
    }
    return {"verified": verified, "unlinked": unlinked, "coverage": coverage}


def case_lifecycle_detail_context(conn: sqlite3.Connection, case_id: int) -> dict[str, Any] | None:
    ensure_case_lifecycle_schema(conn)
    cases = _rows(
        conn,
        """
        SELECT id, case_number, defendant_name, disposition, charges_text,
               original_court, original_case_number, filed_date, sentence_date,
               sentence_text, source_url, status
        FROM court_cases WHERE id = ?
        """,
        (case_id,),
    )
    if not cases:
        return None
    case = cases[0]
    links = _rows(
        conn,
        """
        SELECT l.id AS link_id, l.confidence, l.score, l.reasons, l.status,
               b.id AS booking_id, b.person_name AS booking_person_name,
               b.county_name AS booking_county, b.booking_at, b.booking_number,
               b.charges_summary AS booking_charges, b.source_url AS booking_source_url,
               o.id AS offender_id, o.doc_id, o.status AS offender_status,
               o.release_date, o.facility
        FROM case_lifecycle_links l
        LEFT JOIN jail_bookings b ON b.id = l.booking_id
        LEFT JOIN doc_offenders o ON o.id = l.offender_id
        WHERE l.case_id = ?
        ORDER BY l.status, l.score DESC
        """,
        (case_id,),
    )
    events = _rows(
        conn,
        """
        SELECT event_type, event_date, event_title, source_type, source_id,
               confidence, details
        FROM case_lifecycle_events
        WHERE case_id = ?
        ORDER BY COALESCE(event_date, ''), id
        """,
        (case_id,),
    )
    return {"case": case, "links": links, "events": events}