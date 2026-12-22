"""Admin review queue for paid name-removal / privacy-suppression requests.

Paid requests land in `name_suppression_requests` with status 'pending' (submitted)
then 'paid' (Stripe webhook confirmed). An admin reviews each and either:
  - approves  -> applies the suppression (redacts the name across records) and
                 writes a `suppressed_names` entry; request becomes 'applied'
  - rejects   -> request becomes 'rejected' with a reason

Suppression redacts (does not delete) the person's name. This is a RED-tier,
human-legal action. Nothing is auto-approved from payment state alone: approval
requires a Stripe payment id or an explicit reviewer attestation that the payment
was verified in Stripe, and a request with no checkout session can never be
approved. Every decision is written to `audit_logs`.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from db import get_db
from blueprints.admin import admin_bp
from services.monetization.name_removal_review import (
    BATCH_LIMIT,
    SLA_HOURS,
    analyze_requests,
    bulk_review,
    review_request,
    select_rows,
    sla_counts,
)
from utils.auth_constants import ADMIN_ACCESS_ROLES, OPERATIONS_ROLES

VALID_STATUSES = {'unreviewed', 'pending', 'paid', 'overdue', 'flagged', 'applied', 'rejected', 'all'}
VALID_SORTS = {'priority', 'age', 'newest'}


def _require_admin(write: bool = False):
    if not current_user.is_authenticated:
        abort(401)
    if getattr(current_user, 'role', None) not in ADMIN_ACCESS_ROLES:
        abort(403)
    if write and getattr(current_user, 'role', None) not in OPERATIONS_ROLES:
        abort(403)


def _queue_context(status_filter: str, q: str, overdue: bool, flagged: bool, sort: str):
    conn = get_db()
    try:
        rows = [dict(row) for row in conn.execute(
            '''
            SELECT id, public_user_id, email, person_name, dob, county, status,
                   stripe_session_id, stripe_payment_id, reviewed_by, reviewed_at,
                   applied_at, rejection_reason, created_at, ip_address, notes
              FROM name_suppression_requests
             ORDER BY id
            '''
        ).fetchall()]
    finally:
        conn.close()

    analysis = analyze_requests(rows)
    counts = sla_counts(analysis)
    selected = select_rows(
        analysis,
        status=status_filter,
        q=q,
        overdue=overdue,
        flagged=flagged,
        sort=sort,
    )
    return {
        'rows': selected,
        'counts': counts,
        'status_filter': status_filter,
        'q': q,
        'overdue': overdue,
        'flagged': flagged,
        'sort': sort,
        'sla_hours': SLA_HOURS,
        'batch_limit': BATCH_LIMIT,
        'pending_count': counts['by_status'].get('pending', 0),
        'paid_count': counts['by_status'].get('paid', 0),
        'now': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
    }


@admin_bp.route('/name-removals')
@login_required
def admin_name_removals():
    _require_admin()
    status_filter = (request.args.get('status') or 'unreviewed').strip().lower()
    if status_filter not in VALID_STATUSES:
        status_filter = 'unreviewed'
    q = (request.args.get('q') or '').strip()[:100]
    sort = (request.args.get('sort') or 'priority').strip().lower()
    if sort not in VALID_SORTS:
        sort = 'priority'
    overdue = request.args.get('overdue') in {'1', 'true', 'yes', 'on'}
    flagged = request.args.get('flagged') in {'1', 'true', 'yes', 'on'}

    context = _queue_context(status_filter, q, overdue, flagged, sort)
    context['active_nav'] = 'name-removals'
    context['page_title'] = 'Name Removal Requests'
    context['current_year'] = datetime.now().year
    return render_template('admin_name_removals.html', **context)


def _redirect_queue(status: str = 'unreviewed', message: str = '', category: str = 'success'):
    if message:
        flash(message, category)
    return redirect(url_for('admin.admin_name_removals', status=status))


@admin_bp.route('/name-removals/<int:request_id>/approve', methods=['POST'])
@login_required
def admin_name_removal_approve(request_id):
    _require_admin(write=True)
    payment_verified = request.form.get('payment_verified') in {'1', 'true', 'yes', 'on'}
    conn = get_db()
    try:
        result = review_request(
            conn,
            request_id,
            'approve',
            actor_id=getattr(current_user, 'id', None),
            payment_verified=payment_verified,
            ip_address=request.remote_addr,
        )
    finally:
        conn.close()
    if not result.get('ok'):
        return _redirect_queue('unreviewed', result.get('error', 'Could not approve request.'), 'error')
    if result.get('skipped'):
        return _redirect_queue('unreviewed', f"Request {request_id} is already {result.get('status', 'terminal')}; nothing changed.", 'warning')
    inserted = 'Suppression applied.' if result.get('suppression_inserted') else 'Already suppressed; request marked applied.'
    return _redirect_queue(
        'unreviewed',
        f"Request {request_id} approved. {inserted} Reviewed by user {getattr(current_user, 'id', '?')}.",
    )


@admin_bp.route('/name-removals/<int:request_id>/reject', methods=['POST'])
@login_required
def admin_name_removal_reject(request_id):
    _require_admin(write=True)
    reason = (request.form.get('reason') or '').strip()
    conn = get_db()
    try:
        result = review_request(
            conn,
            request_id,
            'reject',
            actor_id=getattr(current_user, 'id', None),
            reason=reason,
            ip_address=request.remote_addr,
        )
    finally:
        conn.close()
    if not result.get('ok'):
        return _redirect_queue('unreviewed', result.get('error', 'Could not reject request.'), 'error')
    if result.get('skipped'):
        return _redirect_queue('unreviewed', f"Request {request_id} is already {result.get('status', 'terminal')}; nothing changed.", 'warning')
    return _redirect_queue('unreviewed', f"Request {request_id} rejected. Reason recorded.")


@admin_bp.route('/name-removals/bulk', methods=['POST'])
@login_required
def admin_name_removals_bulk():
    _require_admin(write=True)
    decision = (request.form.get('decision') or '').strip().lower()
    if decision not in {'approve', 'reject'}:
        return _redirect_queue('unreviewed', 'Choose approve or reject.', 'error')
    ids = request.form.getlist('ids')
    try:
        ids = [int(value) for value in ids]
    except ValueError:
        return _redirect_queue('unreviewed', 'Invalid request id in selection.', 'error')
    reason = (request.form.get('reason') or '').strip()
    payment_verified = request.form.get('payment_verified') in {'1', 'true', 'yes', 'on'}

    conn = get_db()
    try:
        result = bulk_review(
            conn,
            ids,
            decision,
            actor_id=getattr(current_user, 'id', None),
            reason=reason,
            payment_verified=payment_verified,
            ip_address=request.remote_addr,
        )
    finally:
        conn.close()

    if not result.get('ok'):
        return _redirect_queue('unreviewed', result.get('error', 'Bulk action failed.'), 'error')

    processed = result.get('processed') or []
    skipped = result.get('skipped') or []
    if decision == 'approve':
        inserted = sum(1 for item in processed if item.get('suppression_inserted'))
        message = (f"Approved {len(processed)} request(s); {inserted} new suppression(s) applied. "
                   f"Batch {result['batch_id']}.")
        if skipped:
            message += f" Skipped {len(skipped)} already-terminal request(s)."
    else:
        message = f"Rejected {len(processed)} request(s). Batch {result['batch_id']}."
        if skipped:
            message += f" Skipped {len(skipped)} already-terminal request(s)."
    return _redirect_queue('unreviewed', message)


def _notify_digest(conn, request_ids: list[int], actor_id: int | None, ip_address: str | None) -> dict:
    """Email a digest of overdue requests to the configured reviewer address.

    Notification only — it never changes request status or suppression state.
    """
    recipient = (os.environ.get('MB_NAME_REMOVAL_NOTIFY_EMAIL') or '').strip()
    if not recipient:
        return {'ok': False, 'error': 'MB_NAME_REMOVAL_NOTIFY_EMAIL is not configured.'}

    placeholders = ','.join('?' for _ in request_ids)
    rows = [dict(row) for row in conn.execute(
        f'''
        SELECT id, person_name, county, status, created_at, stripe_payment_id,
               stripe_session_id, notes
          FROM name_suppression_requests
         WHERE id IN ({placeholders})
         ORDER BY id
        ''',
        request_ids,
    ).fetchall()]
    analysis = analyze_requests(rows, conn=conn)
    overdue = [item for item in analysis if item['age_hours'] > SLA_HOURS]
    if not overdue:
        return {'ok': False, 'error': 'No overdue requests in this selection.'}

    lines = []
    for item in overdue[:100]:
        flags = ', '.join(flag['code'] for flag in item['flags']) or 'none'
        lines.append(
            f"<li>#{item['id']} — {item['person_name']} ({item['county'] or 'county not provided'}) "
            f"— {item['age_hours'] / 24:.1f} days old — {item['priority']} — flags: {flags}</li>"
        )
    html = (
        '<html><body><p>Name-removal review SLA breach (72h). '
        f'{len(overdue)} request(s) need human review.</p><ol>{"".join(lines)}</ol>'
        '<p>Open /admin/name-removals?status=overdue . '
        'Suppression is applied only after explicit human approval.</p></body></html>'
    )
    try:
        from services.publishing.morning_briefing import send_email

        send_email(recipient, f'Name-removal SLA: {len(overdue)} overdue request(s)', html)
    except Exception as exc:  # pragma: no cover - depends on outbound SMTP
        return {'ok': False, 'error': f'Notification email failed: {exc}'}

    batch_id = uuid.uuid4().hex[:12]
    conn.execute(
        '''
        INSERT INTO audit_logs (user_id, action, target_type, target_id, ip_address, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?)
        ''',
        (
            actor_id,
            'name_removal.notify',
            'name_suppression_bulk',
            batch_id[:120],
            (ip_address or None)[:128] if ip_address else None,
            str(json.dumps({
                'count': len(overdue),
                'ids': [item['id'] for item in overdue[:100]],
                'recipient_domain': recipient.split('@')[-1] if '@' in recipient else 'unknown',
                'batch_id': batch_id,
            }, sort_keys=True)[:4000]),
        ),
    )
    conn.commit()
    return {'ok': True, 'count': len(overdue), 'batch_id': batch_id}


@admin_bp.route('/name-removals/notify', methods=['POST'])
@login_required
def admin_name_removals_notify():
    _require_admin(write=True)
    ids = request.form.getlist('ids')
    try:
        ids = [int(value) for value in ids]
    except ValueError:
        return _redirect_queue('overdue', 'Invalid request id in notification selection.', 'error')
    if not ids:
        # Default: all overdue unreviewed requests, capped for email size.
        conn = get_db()
        try:
            analysis = analyze_requests([dict(row) for row in conn.execute(
                '''
                SELECT id, public_user_id, email, person_name, dob, county, status,
                       stripe_session_id, stripe_payment_id, reviewed_by, reviewed_at,
                       applied_at, rejection_reason, created_at, ip_address, notes
                  FROM name_suppression_requests
                 ORDER BY id
                '''
            ).fetchall()], conn=conn)
        finally:
            conn.close()
        ids = [item['id'] for item in analysis
               if item['status'] in ('pending', 'paid') and item['age_hours'] > SLA_HOURS][:100]
    if not ids:
        return _redirect_queue('overdue', 'No overdue unreviewed requests to notify.', 'warning')

    conn = get_db()
    try:
        result = _notify_digest(conn, ids, getattr(current_user, 'id', None), request.remote_addr)
    finally:
        conn.close()
    if not result.get('ok'):
        return _redirect_queue('overdue', result.get('error', 'Notification failed.'), 'error')
    return _redirect_queue(
        'overdue',
        f"Notification sent for {result['count']} overdue request(s). Batch {result['batch_id']}.",
    )