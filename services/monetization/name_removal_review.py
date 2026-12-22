"""Prioritized review, duplicate/fraud checks, and audited decisions for
paid name-removal / privacy-suppression requests.

This module is deliberately free of Flask imports so it can be tested against
a temp SQLite database. The review workflow is human-in-the-loop:

* :func:`analyze_requests` ranks open requests by age and risk (duplicate
  payments/sessions, duplicate clusters, unpaid checkout, overdue SLA).
* :func:`review_request` / :func:`bulk_review` apply a single reviewer's
  decision. Approval requires Stripe payment evidence unless the reviewer
  explicitly attests that they verified the payment in Stripe; a request with
  no checkout session can never be approved. Rejection requires a reason.
* Every decision writes an ``audit_logs`` row and updates the request's review
  metadata. Suppression is written only by an explicit approval.

Nothing in this module auto-approves, auto-rejects, or auto-applies a
suppression from payment state alone.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from services.monetization.name_suppression import _normalize_name, record_suppression

SLA_HOURS = 72          # review SLA: 3 days from submission
WARN_HOURS = 24         # "due soon" when 24h of SLA remain
BATCH_LIMIT = 50        # max requests per bulk action
TERMINAL_STATUSES = {'applied', 'rejected'}
OPEN_STATUSES = {'pending', 'paid'}

# Priority tiers (lower number = review sooner). Age is a large scoring term
# within every tier, so oldest requests surface first unless fraud/duplicate
# clustering justifies triaging them first.
TIER_LABELS = {
    1: 'Fraud / duplicate payment',
    2: 'Duplicate cluster (3+)',
    3: 'Overdue (>72h)',
    4: 'Unpaid / no checkout',
    5: 'Duplicate pair',
    6: 'Aging (24–72h)',
    7: 'New',
}

FLAG_LABELS = {
    'DUP_PAYMENT': 'Duplicate Stripe payment',
    'DUP_SESSION': 'Duplicate checkout session',
    'DUP_NAME_COUNTY': 'Duplicate name/county request',
    'DUP_EMAIL': 'Same contact email',
    'MULTI_SUBMITTER': 'Multiple requests from one account',
    'LOOPBACK_IP': 'Loopback/internal IP',
    'NO_CHECKOUT': 'No checkout session',
    'PAYMENT_UNCONFIRMED': 'Payment not confirmed',
    'AMBIGUOUS_DOB': 'Ambiguous DOB format',
    'ALREADY_SUPPRESSED': 'Already suppressed',
}

_ISO_DOB = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_US_DOB = re.compile(r'^(\d{1,2})[/.](\d{1,2})[/.](\d{2}|\d{4})$')


def _now_utc() -> datetime:
    """Naive UTC now, matching the app's stored datetime('now') format."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except ValueError:
        return None


def _hours_between(later: datetime, earlier: datetime | None) -> float:
    if earlier is None:
        return 0.0
    return max(0.0, (later - earlier).total_seconds() / 3600.0)


def _normalize_email(value: str | None) -> str:
    return (value or '').strip().lower().strip('<>')


def _county_key(value: str | None) -> str:
    return (value or '').strip().lower()


def _dob_state(value: str | None) -> tuple[str, bool]:
    """Return (sort_key, is_ambiguous) for a DOB value.

    ISO dates sort cleanly. Mixed-separator or 2-digit-year values are treated
    as ambiguous rather than guessed, because a wrong DOB match can merge two
    different people into one suppression.
    """
    if not value or not str(value).strip():
        return '', False
    text = str(value).strip()
    if _ISO_DOB.match(text):
        try:
            datetime.strptime(text, '%Y-%m-%d')
            return text, False
        except ValueError:
            return '', True
    match = _US_DOB.match(text)
    if not match:
        return '', True
    month, day, year = match.groups()
    if len(year) != 4:
        return '', True
    separator = text[2]
    separator_after_day = text[3 + len(month)]
    if separator_after_day != separator:
        return '', True
    try:
        parsed = datetime(int(year), int(month), int(day))
    except ValueError:
        return '', True
    return parsed.strftime('%Y-%m-%d'), False


def _load_requests(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        '''
        SELECT id, public_user_id, email, person_name, dob, county, status,
               stripe_session_id, stripe_payment_id, reviewed_by, reviewed_at,
               applied_at, rejection_reason, created_at, ip_address, notes
        FROM name_suppression_requests
        ORDER BY id
        '''
    ).fetchall()
    return [dict(row) for row in rows]


def _duplicate_groups(rows: list[dict]) -> dict[tuple[str, str], list[int]]:
    groups: dict[tuple[str, str], list[int]] = {}

    def add(kind: str, key: str, request_id: int) -> None:
        groups.setdefault((kind, key), []).append(request_id)

    for row in rows:
        add('name_county', f"{_normalize_name(row.get('person_name'))}|{_county_key(row.get('county'))}", row['id'])
        email = _normalize_email(row.get('email'))
        if email:
            add('email', email, row['id'])
        payment = (row.get('stripe_payment_id') or '').strip()
        if payment:
            add('payment', payment, row['id'])
        session = (row.get('stripe_session_id') or '').strip()
        if session:
            add('session', session, row['id'])
        submitter = row.get('public_user_id')
        if submitter is not None:
            add('submitter', str(submitter), row['id'])
    return groups


def _suppressed_pairs(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    try:
        rows = conn.execute(
            'SELECT person_name_normalized, county FROM suppressed_names'
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {(row[0], row[1] or '') for row in rows}


def analyze_requests(rows: list[dict], now: datetime | None = None,
                     conn: sqlite3.Connection | None = None) -> list[dict]:
    """Attach age, SLA, duplicate/fraud flags, and priority to request rows.

    ``rows`` may be dicts or sqlite3.Row objects. The input is not mutated;
    a new list of enriched dicts is returned in priority order.
    """
    now = now or _now_utc()
    normalized = [dict(row) for row in rows]
    groups = _duplicate_groups(normalized)
    suppressed = _suppressed_pairs(conn) if conn is not None else set()

    enriched: list[dict] = []
    for row in normalized:
        created = _parse_dt(row.get('created_at'))
        age_hours = _hours_between(now, created)
        due_at = created + timedelta(hours=SLA_HOURS) if created else None
        if age_hours > SLA_HOURS:
            sla_state = 'overdue'
        elif age_hours > SLA_HOURS - WARN_HOURS:
            sla_state = 'due_soon'
        else:
            sla_state = 'ok'

        name_norm = _normalize_name(row.get('person_name'))
        county_norm = _county_key(row.get('county'))
        email_norm = _normalize_email(row.get('email'))
        payment_id = (row.get('stripe_payment_id') or '').strip()
        session_id = (row.get('stripe_session_id') or '').strip()
        submitter = row.get('public_user_id')

        name_county_ids = groups.get(('name_county', f'{name_norm}|{county_norm}'), [])
        email_ids = groups.get(('email', email_norm), []) if email_norm else []
        payment_ids = groups.get(('payment', payment_id), []) if payment_id else []
        session_ids = groups.get(('session', session_id), []) if session_id else []
        submitter_ids = (
            groups.get(('submitter', str(submitter)), []) if submitter is not None else []
        )

        cluster_size = len(name_county_ids)
        flags: list[dict] = []

        def add_flag(code: str, count: int) -> None:
            label = FLAG_LABELS.get(code, code)
            flags.append({'code': code, 'label': label if count <= 1 else f'{label} ({count})', 'count': count})

        if len(payment_ids) > 1:
            add_flag('DUP_PAYMENT', len(payment_ids) - 1)
        if len(session_ids) > 1:
            add_flag('DUP_SESSION', len(session_ids) - 1)
        if cluster_size > 1:
            add_flag('DUP_NAME_COUNTY', cluster_size - 1)
        if len(email_ids) > 1:
            add_flag('DUP_EMAIL', len(email_ids) - 1)
        if len(submitter_ids) > 1:
            add_flag('MULTI_SUBMITTER', len(submitter_ids) - 1)

        ip = (row.get('ip_address') or '').strip()
        if ip in {'127.0.0.1', '::1', '0.0.0.0'}:
            add_flag('LOOPBACK_IP', 1)

        if not session_id:
            add_flag('NO_CHECKOUT', 1)
        elif not payment_id:
            add_flag('PAYMENT_UNCONFIRMED', 1)

        _dob, ambiguous = _dob_state(row.get('dob'))
        if ambiguous:
            add_flag('AMBIGUOUS_DOB', 1)

        if (name_norm, county_norm) in suppressed:
            add_flag('ALREADY_SUPPRESSED', 1)

        # Priority: fraud/duplicate clusters first, then age, then unpaid,
        # then duplicate pairs, then aging/new. Age is added heavily so the
        # queue always leans toward the oldest unreviewed work.
        if len(payment_ids) > 1 or len(session_ids) > 1:
            tier = 1
            score = 100_000
        elif cluster_size >= 3 or len(email_ids) >= 3:
            tier = 2
            score = 80_000
        elif age_hours > SLA_HOURS:
            tier = 3
            score = 60_000
        elif not session_id:
            tier = 4
            score = 50_000
        elif cluster_size == 2 or len(email_ids) == 2:
            tier = 5
            score = 40_000
        elif age_hours > SLA_HOURS - WARN_HOURS:
            tier = 6
            score = 20_000
        else:
            tier = 7
            score = 0
        score += min(age_hours, SLA_HOURS * 10) * 10

        if not session_id:
            payment_state = 'none'
        elif payment_id:
            payment_state = 'confirmed'
        else:
            payment_state = 'unconfirmed'

        duplicate_ids = sorted(
            set(name_county_ids + email_ids + payment_ids + session_ids + submitter_ids)
            - {row['id']}
        )

        enriched.append({
            **row,
            'name_norm': name_norm,
            'county_norm': county_norm,
            'email_norm': email_norm,
            'age_hours': round(age_hours, 1),
            'due_at': due_at.isoformat(timespec='seconds') if due_at else None,
            'sla_state': sla_state,
            'tier': tier,
            'tier_label': TIER_LABELS.get(tier, ''),
            'priority': f'P{tier}',
            'score': score,
            'flags': flags,
            'payment_state': payment_state,
            'cluster_size': cluster_size,
            'duplicate_ids': duplicate_ids,
        })

    enriched.sort(key=lambda item: (-item['score'], -item['age_hours'], item['id']))
    return enriched


def select_rows(analysis: list[dict], status: str = 'unreviewed', q: str = '',
                overdue: bool = False, flagged: bool = False,
                sort: str = 'priority') -> list[dict]:
    """Filter/sort analyzed rows for the admin queue."""
    q = (q or '').strip().lower()
    selected: list[dict] = []
    for item in analysis:
        if status == 'unreviewed':
            if item['status'] not in OPEN_STATUSES:
                continue
        elif status == 'overdue':
            if item['status'] not in OPEN_STATUSES or item['age_hours'] <= SLA_HOURS:
                continue
        elif status == 'flagged':
            if item['status'] not in OPEN_STATUSES or not item['flags']:
                continue
        elif status != 'all':
            if item['status'] != status:
                continue
        if overdue and item['age_hours'] <= SLA_HOURS:
            continue
        if flagged and not item['flags']:
            continue
        if q:
            haystack = ' '.join(
                str(item.get(key) or '') for key in
                ('id', 'email', 'person_name', 'county', 'stripe_session_id', 'stripe_payment_id')
            ).lower()
            if q not in haystack:
                continue
        selected.append(item)

    if sort == 'age':
        selected.sort(key=lambda item: (-item['age_hours'], item['id']))
    elif sort == 'newest':
        selected.sort(key=lambda item: (-item['id'],))
    else:
        selected.sort(key=lambda item: (-item['score'], -item['age_hours'], item['id']))
    return selected


def sla_counts(analysis: list[dict]) -> dict:
    open_rows = [item for item in analysis if item['status'] in OPEN_STATUSES]
    return {
        'total': len(analysis),
        'unreviewed': len(open_rows),
        'overdue': sum(1 for item in open_rows if item['age_hours'] > SLA_HOURS),
        'due_soon': sum(
            1 for item in open_rows
            if SLA_HOURS - WARN_HOURS < item['age_hours'] <= SLA_HOURS
        ),
        'flagged': sum(1 for item in open_rows if item['flags']),
        'fraud': sum(1 for item in open_rows if item['tier'] == 1),
        'applied': sum(1 for item in analysis if item['status'] == 'applied'),
        'rejected': sum(1 for item in analysis if item['status'] == 'rejected'),
        'by_status': {
            status: sum(1 for item in analysis if item['status'] == status)
            for status in ('pending', 'paid', 'applied', 'rejected')
        },
    }


def _audit(conn: sqlite3.Connection, actor_id: int | None, action: str,
           target_id: int, metadata: dict, ip_address: str | None) -> int:
    cursor = conn.execute(
        '''
        INSERT INTO audit_logs (user_id, action, target_type, target_id, ip_address, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?)
        ''',
        (
            actor_id,
            action[:120],
            'name_suppression_request',
            str(target_id)[:120],
            (ip_address or None)[:128] if ip_address else None,
            json.dumps(metadata, sort_keys=True, default=str)[:4000],
        ),
    )
    return int(cursor.lastrowid)


def _review_one(conn: sqlite3.Connection, item: dict, decision: str, actor_id: int | None,
                reason: str, payment_verified: bool, batch_id: str,
                ip_address: str | None) -> dict:
    if item['status'] in TERMINAL_STATUSES:
        return {'ok': True, 'id': item['id'], 'skipped': True, 'status': item['status']}

    if decision == 'approve':
        if not item.get('stripe_session_id') and not item.get('stripe_payment_id'):
            return {'ok': False, 'id': item['id'],
                    'error': 'No checkout session or payment; cannot approve an unpaid request.'}
        if not item.get('stripe_payment_id') and not payment_verified:
            return {'ok': False, 'id': item['id'],
                    'error': 'Payment not confirmed. Verify the Stripe payment and check '
                             '"payment verified", or reject the request.'}
        inserted = record_suppression(
            conn, item['id'], item['person_name'], item.get('county'), actor_id
        )
        conn.execute(
            '''
            UPDATE name_suppression_requests
               SET status='applied',
                   reviewed_by=?,
                   reviewed_at=datetime('now'),
                   applied_at=COALESCE(applied_at, datetime('now'))
             WHERE id=?
            ''',
            (actor_id, item['id']),
        )
        action = 'name_removal.approve'
        suppression_inserted = inserted
    else:
        reason = (reason or '').strip()
        if len(reason) < 3:
            return {'ok': False, 'id': item['id'],
                    'error': 'Rejection reason must be at least 3 characters.'}
        conn.execute(
            '''
            UPDATE name_suppression_requests
               SET status='rejected', rejection_reason=?, reviewed_by=?,
                   reviewed_at=datetime('now')
             WHERE id=?
            ''',
            (reason[:500], actor_id, item['id']),
        )
        action = 'name_removal.reject'
        suppression_inserted = None

    metadata = {
        'decision': decision,
        'reason': reason[:500] if reason else None,
        'payment_verified': bool(payment_verified),
        'had_payment_id': bool(item.get('stripe_payment_id')),
        'had_session_id': bool(item.get('stripe_session_id')),
        'suppression_inserted': suppression_inserted,
        'tier': item['tier'],
        'priority': item['priority'],
        'flags': [flag['code'] for flag in item['flags']],
        'batch_id': batch_id,
        'previous_status': item['status'],
    }
    audit_id = _audit(conn, actor_id, action, item['id'], metadata, ip_address)
    return {'ok': True, 'id': item['id'], 'skipped': False, 'action': action,
            'suppression_inserted': suppression_inserted, 'audit_id': audit_id}


def bulk_review(conn: sqlite3.Connection, request_ids: list[int], decision: str,
                actor_id: int | None, reason: str = '', payment_verified: bool = False,
                ip_address: str | None = None) -> dict:
    """Apply one decision to a batch atomically.

    All selected open requests must pass the payment gate for approval; if any
    does not, nothing is changed. Terminal requests are skipped and reported.
    """
    if decision not in {'approve', 'reject'}:
        return {'ok': False, 'error': 'Unknown decision.'}
    ids = []
    seen: set[int] = set()
    for raw in request_ids or []:
        try:
            request_id = int(raw)
        except (TypeError, ValueError):
            return {'ok': False, 'error': f'Invalid request id: {raw!r}'}
        if request_id not in seen:
            seen.add(request_id)
            ids.append(request_id)
    if not ids:
        return {'ok': False, 'error': 'No requests selected.'}
    if len(ids) > BATCH_LIMIT:
        return {'ok': False, 'error': f'Select at most {BATCH_LIMIT} requests at a time.'}

    placeholders = ','.join('?' for _ in ids)
    rows = [dict(row) for row in conn.execute(
        f'''
        SELECT id, public_user_id, email, person_name, dob, county, status,
               stripe_session_id, stripe_payment_id, reviewed_by, reviewed_at,
               applied_at, rejection_reason, created_at, ip_address, notes
          FROM name_suppression_requests
         WHERE id IN ({placeholders})
         ORDER BY id
        ''',
        ids,
    ).fetchall()]
    if len(rows) != len(ids):
        missing = sorted(set(ids) - {row['id'] for row in rows})
        return {'ok': False, 'error': f'Request(s) not found: {", ".join(map(str, missing))}'}

    analysis = {item['id']: item for item in analyze_requests(rows, conn=conn)}
    batch_id = uuid.uuid4().hex[:12]
    processed: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []

    # Validate everything before mutating, so a bad batch is all-or-nothing.
    for item in rows:
        result = _review_one(conn, analysis[item['id']], decision, actor_id, reason,
                            payment_verified, batch_id, ip_address)
        if result.get('skipped'):
            skipped.append(result)
        elif not result.get('ok'):
            errors.append(result)
        else:
            processed.append(result)

    if errors:
        conn.rollback()
        return {'ok': False, 'error': errors[0]['error'], 'errors': errors,
                'batch_id': batch_id, 'processed': [], 'skipped': []}

    # One summary audit row plus one audit row per request.
    conn.execute(
        '''
        INSERT INTO audit_logs (user_id, action, target_type, target_id, ip_address, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?)
        ''',
        (
            actor_id,
            f'name_removal.bulk_{decision}'[:120],
            'name_suppression_bulk',
            batch_id[:120],
            (ip_address or None)[:128] if ip_address else None,
            json.dumps({
                'decision': decision,
                'count': len(processed),
                'skipped': len(skipped),
                'batch_id': batch_id,
                'payment_verified': bool(payment_verified),
                'reason': (reason or '').strip()[:500] or None,
            }, sort_keys=True, default=str)[:4000],
        ),
    )
    conn.commit()
    return {'ok': True, 'decision': decision, 'batch_id': batch_id,
            'processed': processed, 'skipped': skipped, 'errors': []}


def review_request(conn: sqlite3.Connection, request_id: int, decision: str,
                  actor_id: int | None, reason: str = '',
                  payment_verified: bool = False,
                  ip_address: str | None = None) -> dict:
    """Review a single request. Returns the bulk_review result dict."""
    result = bulk_review(
        conn, [request_id], decision, actor_id, reason=reason,
        payment_verified=payment_verified, ip_address=ip_address,
    )
    if not result.get('ok'):
        return result
    processed = result.get('processed') or []
    if not processed:
        return {'ok': True, 'id': request_id, 'skipped': True,
                'status': 'already terminal'}
    return {'ok': True, 'id': request_id, 'action': processed[0].get('action'),
            'suppression_inserted': processed[0].get('suppression_inserted'),
            'audit_id': processed[0].get('audit_id'), 'batch_id': result['batch_id']}