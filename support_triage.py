"""Support triage helpers for Montana Blotter.

This module is the brain behind ``poll_support_imap.py``. It intentionally
keeps all writes explicit and read-only for record lookups: nothing here
edits ``records``, ``jail_bookings``, or ``blotters``. Support messages are
tracked in the separate ``support_tickets`` table so there is an audit trail
for every inbound email, draft, and escalation.
"""

from __future__ import annotations

import json
import logging
import os
import re
import smtplib
import sqlite3
import ssl
import urllib.request
from datetime import datetime, UTC
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any, Iterable

import config

try:  # dotenv is in the app venv; keep the helper importable without it.
    from dotenv import load_dotenv
except Exception:  # pragma: no cover - optional dependency
    load_dotenv = None  # type: ignore[assignment]

log = logging.getLogger("support_triage")

CATEGORIES = {
    "removal_request",
    "factual_correction",
    "legal_threat",
    "b2b_inquiry",
    "bug_report",
    "general_faq",
    "spam_or_abuse",
}

URGENCIES = {"low", "medium", "high"}

STATUSES = {"auto_replied", "pending_review", "closed_ignored"}

DEFAULT_WEBHOOK_ENV = "MB_SUPPORT_DISCORD_WEBHOOK"

MONTANA_COUNTIES = {
    "beaverhead", "big horn", "blaine", "broadwater", "carbon", "carter",
    "cascade", "chouteau", "custer", "daniels", "dawson", "deer lodge",
    "fallon", "fergus", "flathead", "gallatin", "garfield", "glacier",
    "golden valley", "granite", "hill", "jefferson", "judith basin", "lake",
    "lewis and clark", "liberty", "lincoln", "madison", "mccone", "meagher",
    "mineral", "missoula", "musselshell", "north dakota", "petroleum",
    "philips", "pondera", "pine", "powder river", "prairie", "ravalli",
    "richland", "roosevelt", "rosebud", "sanders", "sheridan", "silver bow",
    "stillwater", "sweet grass", "teton", "toole", "treasure", "valley",
    "wheatland", "wibaux", "yellowstone",
}


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 20000")
    return conn


def ensure_support_tickets(conn: sqlite3.Connection | None = None) -> None:
    """Create/support_tickets and add columns introduced after first deploy."""
    own = conn is None
    if own:
        conn = get_conn()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS support_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                channel TEXT NOT NULL,
                sender_handle TEXT NOT NULL,
                category TEXT NOT NULL,
                urgency TEXT NOT NULL,
                summary TEXT NOT NULL,
                raw_message TEXT NOT NULL,
                has_attachments INTEGER NOT NULL DEFAULT 0,
                matched_record_id TEXT,
                db_match_summary TEXT,
                draft_reply TEXT,
                status TEXT NOT NULL DEFAULT 'pending_review',
                reviewed_by TEXT,
                resolved_at TEXT,
                external_id TEXT UNIQUE,
                reviewed_at TEXT,
                discord_notified_at TEXT,
                attachment_paths TEXT
            )
            """
        )
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(support_tickets)")}
        additions = {
            "external_id": "ADD COLUMN external_id TEXT UNIQUE",
            "reviewed_at": "ADD COLUMN reviewed_at TEXT",
            "discord_notified_at": "ADD COLUMN discord_notified_at TEXT",
            "attachment_paths": "ADD COLUMN attachment_paths TEXT",
            "db_match_summary": "ADD COLUMN db_match_summary TEXT",
        }
        for name, ddl in additions.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE support_tickets {ddl}")
        conn.commit()
    finally:
        if own:
            conn.close()


def log_ticket(
    *,
    channel: str,
    sender_handle: str,
    category: str,
    urgency: str,
    summary: str,
    raw_message: str,
    status: str,
    draft_reply: str | None = None,
    matched_record_id: str | None = None,
    db_match_summary: str | None = None,
    has_attachments: bool = False,
    external_id: str | None = None,
    attachment_paths: str | None = None,
) -> int:
    """Insert a ticket. Returns the existing id when external_id is a duplicate."""
    if category not in CATEGORIES:
        raise ValueError(f"unknown category: {category}")
    if urgency not in URGENCIES:
        raise ValueError(f"unknown urgency: {urgency}")
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")

    own = False
    conn = get_conn()
    try:
        ensure_support_tickets(conn)
        if external_id:
            row = conn.execute(
                "SELECT id FROM support_tickets WHERE external_id = ? LIMIT 1",
                (external_id,),
            ).fetchone()
            if row:
                log.info("Duplicate ticket ignored: external_id=%s id=%s", external_id, row["id"])
                return int(row["id"])

        cur = conn.execute(
            """
            INSERT INTO support_tickets
                (created_at, channel, sender_handle, category, urgency, summary,
                 raw_message, has_attachments, matched_record_id, db_match_summary, draft_reply,
                 status, external_id, attachment_paths)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utcnow(),
                channel,
                sender_handle,
                category,
                urgency,
                summary,
                raw_message,
                1 if has_attachments else 0,
                matched_record_id,
                db_match_summary,
                draft_reply,
                status,
                external_id,
                attachment_paths,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def update_ticket(ticket_id: int, **fields: Any) -> None:
    allowed = {
        "status", "reviewed_by", "resolved_at", "reviewed_at",
        "discord_notified_at", "draft_reply", "matched_record_id",
        "db_match_summary",
    }
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update fields: {sorted(bad)}")
    if not fields:
        return
    assignments = ", ".join(f"{key} = ?" for key in fields)
    conn = get_conn()
    try:
        ensure_support_tickets(conn)
        conn.execute(
            f"UPDATE support_tickets SET {assignments} WHERE id = ?",
            (*fields.values(), int(ticket_id)),
        )
        conn.commit()
    finally:
        conn.close()


def latest_ticket(status: str = "pending_review") -> dict | None:
    conn = get_conn()
    try:
        ensure_support_tickets(conn)
        row = conn.execute(
            "SELECT * FROM support_tickets WHERE status = ? ORDER BY id DESC LIMIT 1",
            (status,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def find_ticket_by_external_id(external_id: str) -> dict | None:
    if not external_id:
        return None
    conn = get_conn()
    try:
        ensure_support_tickets(conn)
        row = conn.execute(
            "SELECT * FROM support_tickets WHERE external_id = ? LIMIT 1",
            (external_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_ticket(ticket_id: int) -> dict | None:
    conn = get_conn()
    try:
        ensure_support_tickets(conn)
        row = conn.execute(
            "SELECT * FROM support_tickets WHERE id = ?", (int(ticket_id),)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Record lookup (read-only)
# ---------------------------------------------------------------------------

def _normalise_county(county: str | None) -> str | None:
    if not county:
        return None
    value = county.strip().lower()
    value = re.sub(r"\s+", " ", value)
    if value.endswith(" county"):
        value = value[: -len(" county")]
    return value


def _county_values(county: str | None) -> tuple[str, ...]:
    normalised = _normalise_county(county)
    if not normalised:
        return ()
    return (normalised.replace(" ", "_"), normalised)


def _name_tokens(name: str) -> list[str]:
    cleaned = name.strip()
    # "Last, First Middle" -> tokens in a stable order, both orders are tried
    # by the query builder below.
    cleaned = re.sub(r"\s+", " ", cleaned)
    tokens = [part for part in re.split(r"[,\s]+", cleaned) if part]
    stop = {"mr", "mrs", "ms", "dr", "miss"}
    return [token for token in tokens if token.lower() not in stop]


def lookup_record(
    name: str | None = None,
    county: str | None = None,
    booking_id: str | None = None,
) -> dict:
    """Read-only lookup in the live SQLite records database.

    Returns a small JSON-safe dict. Never returns contact details or full
    charge text; the caller decides how much of the summary to surface.
    """
    result: dict[str, Any] = {
        "matched": False,
        "matched_record_id": None,
        "source": None,
        "summary": "No matching record found.",
        "count": 0,
    }

    booking_id = (booking_id or "").strip()
    name = (name or "").strip()
    county = _normalise_county(county)

    conn = get_conn()
    try:
        if booking_id:
            rows = conn.execute(
                """
                SELECT * FROM jail_bookings
                WHERE booking_number = ? OR booking_number LIKE ?
                ORDER BY CASE WHEN is_current = 1 THEN 0 ELSE 1 END,
                         COALESCE(last_seen_at, created_at) DESC
                LIMIT 5
                """,
                (booking_id, f"%{booking_id}%"),
            ).fetchall()
            if rows:
                row = rows[0]
                result.update(
                    matched=True,
                    matched_record_id=str(row["id"]),
                    source="jail_bookings",
                    count=len(rows),
                    summary=(
                        f"jail_bookings id {row['id']}: {row['person_name']} — "
                        f"{row['county_name']}, {row['facility_name'] or 'facility not recorded'}; "
                        f"booking {row['booking_number']}; "
                        f"status {'current' if row['is_current'] else 'not current'}; "
                        f"last seen {row['last_seen_at'] or row['created_at']}"
                    ),
                )
            else:
                result["summary"] = f"No jail booking found for booking number {booking_id}."
            return result

        if name:
            tokens = _name_tokens(name)
            if len(tokens) >= 2:
                # Try "Last, First" and "First Last" by requiring all tokens in
                # the stored "Last, First MI" string. SQLite LIKE is
                # case-insensitive for ASCII by default.
                where = " AND ".join("person_name LIKE ?" for _ in tokens)
                params: list[Any] = [f"%{token}%" for token in tokens]
                order = " DESC, id DESC"
            elif tokens:
                where = "person_name LIKE ?"
                params = [f"%{tokens[0]}%"]
                order = " DESC, id DESC"
            else:
                where = ""
                params = []
                order = ""

            county_sql = ""
            if county:
                county_sql = "AND (county_slug = ? OR LOWER(county_name) = ?)"
                params.extend(_county_values(county))

            if where:
                rows = conn.execute(
                    f"""
                    SELECT * FROM jail_bookings
                    WHERE {where} {county_sql}
                    ORDER BY CASE WHEN is_current = 1 THEN 0 ELSE 1 END,
                             COALESCE(last_seen_at, created_at) DESC
                    LIMIT 5
                    """,
                    (*params,),
                ).fetchall()
                if rows:
                    row = rows[0]
                    result.update(
                        matched=True,
                        matched_record_id=str(row["id"]),
                        source="jail_bookings",
                        count=len(rows),
                        summary=(
                            f"jail_bookings id {row['id']}: {row['person_name']} — "
                            f"{row['county_name']}, {row['facility_name'] or 'facility not recorded'}; "
                            f"booking {row['booking_number']}; "
                            f"status {'current' if row['is_current'] else 'not current'}; "
                            f"last seen {row['last_seen_at'] or row['created_at']}"
                        ),
                    )
                else:
                    result["summary"] = (
                        f"No current or historical jail booking found for "
                        f"“{name}”" + (f" in {county.title()}" if county else "") + "."
                    )
            return result

        # County-only: report that the feed is loaded, not individual people.
        if county:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n, MAX(COALESCE(last_seen_at, created_at)) AS last_sync
                FROM jail_bookings
                WHERE is_current = 1
                  AND (county_slug = ? OR LOWER(county_name) = ?)
                """,
                _county_values(county),
            ).fetchone()
            count = int(row["n"] or 0) if row else 0
            result["count"] = count
            if count:
                result["summary"] = (
                    f"County feed loaded: {count} current booking(s) in "
                    f"{county.title()}; last activity {row['last_sync'] or 'unknown'}."
                )
            else:
                result["summary"] = f"No current bookings loaded for {county.title()}."
            return result

        result["summary"] = "No name, county, or booking ID was provided for lookup."
        return result
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

_REMOVAL = (
    "remove my", "remove the", "removal request", "record removal", "take it down",
    "take down", "takedown", "expunge", "expunction", "seal my", "sealing order",
    "dismiss", "dismissal", "delete my record", "delete the record", "get rid of my",
    "purge my", "mugshot", "booking photo", "booking photo",
)

_CORRECTION = (
    "correction", "please correct", "correct the", "misspelled", "misspelling",
    "typo", "incorrect", "inaccurate", "wrong charge", "wrong name", "wrong date",
    "wrong booking", "already released", "no longer in custody", "has been released",
    "was released", "outdated", "not the right charge", "incorrect charge",
    "wrong information", "info is wrong",
)

_LEGAL_STRONG = (
    "lawsuit", "law suit", "defamation", "libel", "subpoena", "cease and desist",
    "legal action", "demand letter", "attorney general", "legal counsel",
    "representing me", "represent me", "rights violation", "malpractice",
    "i am contacting a lawyer", "i'm contacting a lawyer", "i'm writing a lawyer",
    "i am writing a lawyer",
)

_B2B = (
    "bail bond", "bondsman", "bail bondsman", "defense attorney", "criminal defense",
    "attorney", "lawyer", "law firm", "newsroom", "reporter", "press", "api",
    "csv", "data feed", "feeds", "sponsorship", "advertis", "partnership",
    "subscription", "service area", "county alerts", "daily digest", "bulk data",
    "license to operate", "media coverage",
)

_BUG = (
    "broken", "not working", "doesn't work", "does not work", "error", "bug",
    "site down", "website is down", "won't load", "will not load", "not updating",
    "roster not", "search not working", "page won't", "page will not", "crash",
    "freeze", "mobile layout", "formatting", "button doesn't", "button does not",
)

_SPAM = (
    "subscribe", "unsubscribe", "click the link", "limited offer", "casino",
    "online loan", "debt relief", "seo", "backlink", "make money", "crypto",
    "investment", "promo", "discount", "free trial", "winner", "prize",
    "whatsapp", "telegram", "refer your friends", "make cash",
)

_THREAT = (
    "threat", "kill", "shoot", "stab", "harm", "violent", "dox", "doxxing",
    "harass", "stalk", "swat", "burn", "death threat", "slur", "where you live",
    "i know your", "i can find you", "you should be afraid", "i'll find you",
)

_IDENTITY = (
    "not me", "not the person", "wrong person", "mistaken identity", "someone else",
    "my brother", "my son", "my daughter", "my father", "my mother", "my husband",
    "my wife", "different person", "not the same person", "isn't me", "not the same",
)

_FAQ = (
    "how often", "how often is", "how often do", "where do you get", "where does",
    "data source", "where is the data", "how do i search", "how do you search",
    "can you check", "looking for", "do you have", "in custody", "booking status",
    "jail roster", "is .* in jail", "is .* booked", "my brother", "my son",
    "my daughter", "my husband", "my wife", "my father", "my mother", "released?",
)

_REMOVAL_NEGATIVE = (
    "mailing list", "newsletter", "opt out", "opt-out", "unsubscribe from",
)

_NEWSLETTER_REMOVAL = re.compile(
    r"\bremove\b[^\n]{0,60}\b(?:mailing list|newsletter|email list|notifications)\b",
    re.I,
)


def _has_any(text: str, phrases: Iterable[str]) -> bool:
    return any(re.search(pattern, text, re.I) for pattern in phrases)


def _has_legal_context(text: str) -> bool:
    if _has_any(text, _LEGAL_STRONG):
        return True
    for match in re.finditer(r"\b(?:attorney|lawyer|law firm|public defender|defense attorney)\b", text, re.I):
        window = text[max(0, match.start() - 250): match.end() + 400].lower()
        if _has_any(window, _LEGAL_STRONG):
            return True
    return False


def _has_identity_mismatch(text: str) -> bool:
    return _has_any(text, _IDENTITY)


def classify(subject: str, body: str, has_attachments: bool = False) -> dict:
    """Return category/urgency/reason plus an auto-reply eligibility flag."""
    text = f"{subject}\n{body}"
    lowered = text.lower()

    # Safety/abuse content is never auto-replied, even if other keywords match.
    if _has_any(lowered, _THREAT) and not _has_any(lowered, _REMOVAL + _CORRECTION):
        return {
            "category": "spam_or_abuse",
            "urgency": "high",
            "reason": "Safety or abuse language; human review required before any reply.",
            "auto_reply_eligible": False,
        }

    if _has_legal_context(lowered):
        return {
            "category": "legal_threat",
            "urgency": "high",
            "reason": "Mentions an attorney, legal action, or similar legal threat.",
            "auto_reply_eligible": False,
        }

    if _NEWSLETTER_REMOVAL.search(lowered):
        return {
            "category": "spam_or_abuse",
            "urgency": "low",
            "reason": "Newsletter or mailing-list opt-out, not a blotter/record request.",
            "auto_reply_eligible": False,
        }

    # Opt-outs and newsletter removals are not record-removal requests.
    removal_like = _has_any(lowered, _REMOVAL)
    if removal_like and not _has_any(lowered, _REMOVAL_NEGATIVE):
        urgency = "high" if (has_attachments or _has_identity_mismatch(lowered)) else "medium"
        return {
            "category": "removal_request",
            "urgency": urgency,
            "reason": "Requests removal or takedown of a blotter/booking entry.",
            "auto_reply_eligible": False,
        }

    if _has_any(lowered, _CORRECTION):
        urgency = "high" if _has_identity_mismatch(lowered) else "medium"
        return {
            "category": "factual_correction",
            "urgency": urgency,
            "reason": "Reports a name, charge, date, or status correction.",
            "auto_reply_eligible": False,
        }

    if _has_any(lowered, _BUG):
        return {
            "category": "bug_report",
            "urgency": "medium",
            "reason": "Reports a site, search, or roster-update problem.",
            "auto_reply_eligible": False,
        }

    if _has_any(lowered, _B2B):
        return {
            "category": "b2b_inquiry",
            "urgency": "low",
            "reason": "Business or media inquiry about feeds, access, ads, or sponsorship.",
            "auto_reply_eligible": not has_attachments,
        }

    if _has_any(lowered, _SPAM):
        return {
            "category": "spam_or_abuse",
            "urgency": "low",
            "reason": "Unrelated commercial or automated message.",
            "auto_reply_eligible": False,
        }

    if any(re.search(pattern, lowered, re.I) for pattern in _FAQ):
        return {
            "category": "general_faq",
            "urgency": "low",
            "reason": "General question about updates, data sources, or a person's status.",
            "auto_reply_eligible": not has_attachments,
        }

    return {
        "category": "general_faq",
        "urgency": "low",
        "reason": "No clear category matched; routed for review rather than auto-replied.",
        "auto_reply_eligible": False,
    }


# ---------------------------------------------------------------------------
# Entities
# ---------------------------------------------------------------------------

_NAME_STOP = {
    "montana", "blotter", "mt", "court", "county", "sheriff", "police", "deputy",
    "officer", "the", "this", "that", "please", "hello", "hi", "hey", "thanks",
    "thank", "regards", "sincerely", "best", "sent", "monday", "tuesday", "wednesday",
    "thursday", "friday", "saturday", "sunday", "january", "february", "march",
    "april", "may", "june", "july", "august", "september", "october", "november",
    "december",
}


def _is_name_token(token: str) -> bool:
    if not token or len(token) < 2:
        return False
    if token.lower() in _NAME_STOP:
        return False
    return token[0].isupper() and token[1:].islower()


def extract_entities(text: str) -> dict:
    """Best-effort extraction of a person name, county, and booking/case number."""
    candidates: list[str] = []

    patterns = (
        r"\bmy\s+(?:brother|sister|father|mother|son|daughter|husband|wife|friend|neighbor|partner)\s*,?\s*([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2})",
        r"\b(?:name|looking for|searching for|trying to find|checking on)\s*,?\s*(?:of\s+)?([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2})",
        r"\b(?:spelling of|spelled wrong|correct the (?:name|spelling|record) for)\s*,?\s*([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2})",
        r"\b([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){1,2})\s+in\s+(?:the\s+)?(?:[A-Z][a-z]+\s+)?county\b",
        r"\b([A-Z][A-Za-z'-]+),\s*([A-Z][A-Za-z'-]+)\b",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.I):
            if len(match.groups()) >= 2 and "," in match.group(0):
                last, first = match.group(1), match.group(2)
                if _is_name_token(last) and _is_name_token(first):
                    candidates.append(f"{last} {first}")
                continue
            raw = match.group(1)
            tokens = [part for part in re.split(r"\s+", raw.strip()) if part]
            if len(tokens) >= 2 and all(_is_name_token(token) for token in tokens[:2]):
                candidates.append(" ".join(tokens[:2]))

    # Also catch "First Last" pairs that follow a colon or dash.
    for match in re.finditer(r"[:\-–]\s*([A-Z][a-z]+)\s+([A-Z][a-z]+)\b", text):
        candidate = f"{match.group(1)} {match.group(2)}"
        if _is_name_token(match.group(1)) and _is_name_token(match.group(2)):
            candidates.append(candidate)

    seen: set[str] = set()
    name = None
    for candidate in candidates:
        parts = candidate.split()
        if parts and parts[0].lower() in MONTANA_COUNTIES:
            continue
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        name = candidate
        break

    county = None
    for candidate in sorted(MONTANA_COUNTIES, key=len, reverse=True):
        if re.search(rf"\b{re.escape(candidate)}\b", text, re.I):
            county = candidate.title()
            break

    booking_id = None
    id_match = re.search(
        r"\b(?:booking(?:\s*#|\s*no\.?|\s*number)?|case\s*#?|id|confirmation)\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{3,20})\b",
        text,
        re.I,
    )
    if id_match:
        booking_id = id_match.group(1).strip()
    else:
        for match in re.finditer(r"\b(\d{6,10})\b", text):
            candidate = match.group(1)
            # Ignore obvious years, phone fragments, and timestamps.
            if candidate in {"2026", "2025", "2024", "2023", "2022", "2021", "2020"}:
                continue
            booking_id = candidate
            break

    return {"name": name, "county": county, "booking_id": booking_id}


# ---------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------

def draft_reply(category: str, entities: dict | None = None) -> str:
    """Return a short, legally careful reply for a category."""
    if category == "removal_request":
        return (
            "Thanks for reaching out. mtblotter.com aggregates official public records "
            "published by Montana law enforcement agencies, so we can’t remove an active "
            "record on request alone. If you have official court documentation — such as "
            "a dismissal, expungement, or sealing order — reply with it and our team will "
            "review it promptly. We can’t guarantee a specific outcome, but we’ll take a look."
        )
    if category == "factual_correction":
        return (
            "Thanks for flagging this. We pull records directly from the county’s official "
            "feed, and we’ve queued your report for manual verification against the source "
            "agency record. If you can include the person’s name, county, and booking or case "
            "number, that will help us locate the entry quickly."
        )
    if category == "b2b_inquiry":
        return (
            "Thanks for your interest. mtblotter.com covers 56 Montana counties and offers "
            "automated county alerts, daily digests, and sponsorship slots. Which counties "
            "do you prioritize, and would you prefer real-time alerts, daily digests, or "
            "CSV/API access?"
        )
    if category == "bug_report":
        return (
            "Thanks for letting us know. Could you share the page URL, the device or browser "
            "you’re using, and roughly what you saw? We’ve logged this for review so our team "
            "can look into it."
        )
    if category == "spam_or_abuse":
        return ""
    # general_faq
    return (
        "Thanks for reaching out. mtblotter.com pulls from official county feeds, and "
        "listings update automatically throughout the day. You can search the name at "
        "mtblotter.com for the current listing. We can’t confirm or deny custody status "
        "directly by email, but the live search is the most current source."
    )


# ---------------------------------------------------------------------------
# Delivery helpers
# ---------------------------------------------------------------------------

def _webhook_url() -> str:
    if load_dotenv is not None:
        load_dotenv("/opt/montanablotter/.env", override=False)
    return (os.environ.get(DEFAULT_WEBHOOK_ENV) or "").strip()


def _discord_color(urgency: str) -> int:
    return {"high": 0xD93D3D, "medium": 0xE6A23C, "low": 0x4C9AFF}.get(urgency, 0x4C9AFF)


def build_discord_payload(ticket: dict) -> dict:
    proposed = ticket.get("draft_reply") or "(no draft)"
    db_match = ticket.get("db_match_summary") or (
        "No record match recorded"
        if not ticket.get("matched_record_id")
        else f"Record ID {ticket.get('matched_record_id')}"
    )
    embed = {
        "title": f"Support review — ticket #{ticket['id']}",
        "color": _discord_color(ticket.get("urgency", "low")),
        "fields": [
            {"name": "Category", "value": ticket.get("category", "unknown"), "inline": True},
            {"name": "Urgency", "value": ticket.get("urgency", "low"), "inline": True},
            {"name": "Channel", "value": ticket.get("channel", "unknown"), "inline": True},
            {"name": "Sender", "value": str(ticket.get("sender_handle", ""))[:500], "inline": False},
        ],
        "description": (
            f"**Reason:** {ticket.get('summary', '')}\n\n"
            f"**DB match:** {db_match}\n\n"
            f"**Proposed reply:**\n```\n{proposed[:1800]}\n```"
        ),
        "footer": {"text": "Review in Discord, then reply in the support queue or edit the draft."},
        "timestamp": utcnow(),
    }
    return {
        "username": "Montana Blotter Support",
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }


def post_discord(ticket: dict) -> bool:
    url = _webhook_url()
    if not url:
        log.error("No %s configured; escalation card written to log only.", DEFAULT_WEBHOOK_ENV)
        return False
    payload = json.dumps(build_discord_payload(ticket)).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "MontanaBlotterSupportBot/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return 200 <= response.status < 300
    except Exception as exc:
        log.error("Discord webhook failed for ticket %s: %s", ticket.get("id"), exc)
        return False


def send_email(to_address: str, subject: str, body: str) -> tuple[bool, str]:
    """Send a plain-text reply through the site's SMTP credentials."""
    if not to_address or "@" not in to_address:
        return False, "invalid recipient"
    server = config.SMTP_SERVER or "smtp.dreamhost.com"
    port = int(config.SMTP_PORT or 587)
    user = config.SMTP_USER or config.EMAIL_USER
    password = config.SMTP_PASSWORD or ""
    if not user or not password:
        return False, "smtp credentials not configured"

    message = EmailMessage()
    message["From"] = user
    message["To"] = to_address
    message["Subject"] = subject
    message["X-MTBLOTTER-AUTOREPPLY"] = "1"
    message.set_content(body)

    context = ssl.create_default_context()
    try:
        with smtplib.SMTP(server, port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.login(user, password)
            smtp.send_message(message)
        return True, ""
    except Exception as exc:
        return False, str(exc)[:300]