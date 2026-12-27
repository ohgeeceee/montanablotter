"""Small, privacy-conscious funnel event helper.

Events use the existing subscribe_events table so no new schema is required.
Emails and IPs are hashed; the source string carries plan/county context.
"""

from __future__ import annotations

import hashlib
import sqlite3

from flask import has_request_context, request

from db import get_db


def _hash(value: str) -> str:
    return hashlib.sha256((value or '').strip().lower().encode()).hexdigest()[:16]


def log_event(
    event_type: str,
    *,
    source: str = '',
    page_path: str = '',
    email: str = '',
    plan: str = '',
    county: str = '',
    user_id: int | None = None,
) -> None:
    """Best-effort funnel event; never let analytics break a purchase/signup."""
    event_type = (event_type or '').strip()[:40]
    if not event_type:
        return
    safe_source = (source or '').strip()[:80]
    safe_path = (page_path or (request.path if has_request_context() else '')).strip()[:255]
    safe_plan = (plan or '').strip()[:40]
    safe_county = (county or '').strip()[:80]
    if safe_plan:
        safe_source = f"{safe_source}:{safe_plan}" if safe_source else safe_plan
    if safe_county:
        safe_source = f"{safe_source}:{safe_county}" if safe_source else safe_county
    ip_hash = ''
    try:
        from flask import request as _request
        ip = _request.headers.get('X-Forwarded-For', _request.remote_addr or '') or ''
        ip_hash = hashlib.sha256(ip.encode()).hexdigest()[:16]
    except Exception:
        pass
    referrer = (request.referrer or '')[:500] if has_request_context() else ''
    email_hash = _hash(email) if email else ''
    try:
        conn = get_db()
        try:
            conn.execute(
                '''
                INSERT INTO subscribe_events
                    (event_type, source, page_path, ip_hash, referrer, email_hash)
                VALUES (?, ?, ?, ?, ?, ?)
                ''',
                (event_type, safe_source, safe_path, ip_hash, referrer, email_hash),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        # Analytics must never fail a checkout or signup.
        pass
