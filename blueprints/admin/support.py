"""Support-triage admin console.

Full interface over the ``support_tickets`` table (written by
``poll_support_imap.py`` / ``support_triage.py``) plus an internal note table.

Tabs: pending review, approved, resolved, rejected, all. The detail view shows
the sender, subject/classification, body, matched record (with one-click
open/redact/remove actions), Discord notification state, and all timestamps.

Actions:
  * change status (pending review → approved / resolved / rejected / closed)
  * append an internal admin note
  * re-send the escalation card to the configured Discord webhook
  * open, redact, or remove the referenced blotter record where it exists

Every mutation is audited in ``audit_logs`` and all SQL is parameterized.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from flask import (
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

from db import get_db
from blueprints.admin import _log_admin_action, admin_bp

import support_triage as st

#: Statuses a reviewer can move a ticket to from the console.
VALID_STATUSES = {
    "pending_review",
    "approved",
    "resolved",
    "rejected",
    "closed_ignored",
    "auto_replied",
}

TAB_STATUSES = [
    ("pending_review", "Pending review"),
    ("approved", "Approved"),
    ("resolved", "Resolved"),
    ("rejected", "Rejected"),
    ("all", "All"),
]

STATUS_LABELS = {
    "pending_review": "Pending review",
    "approved": "Approved",
    "resolved": "Resolved",
    "rejected": "Rejected",
    "closed_ignored": "Closed (ignored)",
    "auto_replied": "Auto-replied",
}

STATUS_PILLS = {
    "pending_review": "amber",
    "approved": "emerald",
    "resolved": "slate",
    "rejected": "rose",
    "closed_ignored": "slate",
    "auto_replied": "sky",
}

#: Response templates. ``{{ placeholders }}`` are filled per ticket at render time.
RESPONSE_TEMPLATES = [
    {
        "key": "removal_confirmed",
        "title": "Record Removal Confirmed",
        "body": (
            "Hello {{ sender_name }},\n\n"
            "This confirms that we received your removal request for the record referenced below. "
            "Our team has logged the request and will review it under the applicable process.\n\n"
            "Record: {{ record_summary }}\n"
            "Reference: ticket #{{ ticket_id }}\n\n"
            "We will follow up at this address if we need additional information. "
            "Please do not send sensitive personal information beyond what is required to handle the request.\n\n"
            "Montana Blotter Support"
        ),
    },
    {
        "key": "record_correction",
        "title": "Record Correction",
        "body": (
            "Hello {{ sender_name }},\n\n"
            "Thank you for flagging the following detail: {{ correction_detail }}\n\n"
            "We have recorded the correction request against the matched record:\n"
            "{{ record_summary }}\n\n"
            "A reviewer will verify the source before any public correction is published. "
            "Reference: ticket #{{ ticket_id }}\n\n"
            "Montana Blotter Support"
        ),
    },
    {
        "key": "b2b_sponsor",
        "title": "B2B / Sponsor Inquiry",
        "body": (
            "Hello {{ sender_name }},\n\n"
            "Thanks for reaching out about a partnership or listing. Our partnerships team reviews "
            "bail bondsman, attorney, and local-sponsor placements.\n\n"
            "Inquiry: {{ inquiry_detail }}\n"
            "Reference: ticket #{{ ticket_id }}\n\n"
            "We will respond with rate cards, placement options, and next steps within two business days.\n\n"
            "Montana Blotter Partnerships"
        ),
    },
]


def _require_admin():
    if not current_user.is_authenticated:
        abort(401)
    if not getattr(current_user, "can_access_admin", False):
        abort(403)


def _ensure_schema(conn: sqlite3.Connection) -> None:
    st.ensure_support_tickets(conn)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS support_ticket_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL REFERENCES support_tickets(id) ON DELETE CASCADE,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_support_ticket_notes_ticket ON support_ticket_notes (ticket_id, id)"
    )


def _status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {status: 0 for status, _ in TAB_STATUSES}
    counts["all"] = 0
    for status, count in conn.execute("SELECT status, COUNT(*) FROM support_tickets GROUP BY status"):
        key = status if status in counts else "all"
        counts[key] = counts.get(key, 0) + int(count)
    return counts


def _ticket_list(conn: sqlite3.Connection, status: str, q: str, limit: int = 200) -> list[dict[str, Any]]:
    if status not in {"pending_review", "approved", "resolved", "rejected", "all"}:
        status = "pending_review"
    base_columns = (
        "SELECT id, created_at, channel, sender_handle, category, urgency, summary,\n"
        "       status, matched_record_id, discord_notified_at, resolved_at, reviewed_by\n"
        "  FROM support_tickets"
    )
    order_limit = " ORDER BY id DESC LIMIT ?"

    if status != "all" and q:
        like = f"%{q}%"
        rows = conn.execute(
            base_columns
            + " WHERE status = ? AND (sender_handle LIKE ? OR summary LIKE ?"
            + " OR raw_message LIKE ? OR external_id LIKE ?)"
            + order_limit,
            (status, like, like, like, like, limit),
        ).fetchall()
    elif status != "all":
        rows = conn.execute(
            base_columns + " WHERE status = ?" + order_limit,
            (status, limit),
        ).fetchall()
    elif q:
        like = f"%{q}%"
        rows = conn.execute(
            base_columns
            + " WHERE (sender_handle LIKE ? OR summary LIKE ? OR raw_message LIKE ?"
            + " OR external_id LIKE ?)"
            + order_limit,
            (like, like, like, like, limit),
        ).fetchall()
    else:
        rows = conn.execute(base_columns + order_limit, (limit,)).fetchall()
    return [dict(row) for row in rows]


def _resolve_record(conn: sqlite3.Connection, ticket: dict[str, Any]) -> dict[str, Any] | None:
    """Find the record referenced by a ticket and describe available actions."""
    raw_id = (ticket.get("matched_record_id") or "").strip()
    if not raw_id:
        return None

    # Jail bookings carry the id as a string in matched_record_id.
    row = conn.execute(
        """
        SELECT id, person_name, county_name, facility_name, booking_number, is_current,
               blotter_id, last_seen_at
          FROM jail_bookings
         WHERE id = ? OR booking_number = ?
         LIMIT 1
        """,
        (raw_id, raw_id),
    ).fetchone()
    if row:
        actions = [
            {"label": "Open jail bookings", "url": url_for("admin.admin_jail_bookings"), "style": "primary"},
        ]
        if row["blotter_id"]:
            actions.append(
                {
                    "label": "Remove blotter",
                    "url": url_for("admin.admin_delete_blotter", blotter_id=int(row["blotter_id"])),
                    "style": "danger",
                    "method": "POST",
                    "confirm": f"Delete blotter {row['blotter_id']} and its records? This cannot be undone.",
                }
            )
        return {
            "source": "jail_bookings",
            "id": int(row["id"]),
            "label": f"{row['person_name']} — {row['county_name'] or 'county not recorded'}",
            "detail": f"Booking {row['booking_number'] or '—'} · {'current' if row['is_current'] else 'not current'}",
            "actions": actions,
        }

    # Records table: resolve to the published post so reviewers can redact/status it.
    record = conn.execute(
        """
        SELECT id, county, incident_date, incident_type, location
          FROM records
         WHERE id = ?
        """,
        (int(raw_id) if raw_id.isdigit() else -1,),
    ).fetchone()
    if not record:
        return None

    post = conn.execute(
        "SELECT id, title, audit_status, case_status FROM posts WHERE record_id = ? ORDER BY id DESC LIMIT 1",
        (record["id"],),
    ).fetchone()
    actions = [
        {"label": "Open review queue", "url": url_for("admin.redaction_queue"), "style": "primary"},
    ]
    if post:
        actions.insert(
            0,
            {
                "label": "Redact post",
                "url": url_for("admin.redact_post", post_id=int(post["id"])),
                "style": "warning",
            },
        )
        actions.append(
            {
                "label": "Open review queue (remove/status)",
                "url": url_for("admin.redaction_queue"),
                "style": "danger",
                "method": "GET",
                "note": "Use the post's remove/status action in the review queue.",
            }
        )
    return {
        "source": "records",
        "id": int(record["id"]),
        "label": f"{record['county'] or 'County not recorded'} · {record['incident_date'] or 'date not recorded'}",
        "detail": f"{record['incident_type'] or 'Incident type not recorded'} · {record['location'] or 'location not recorded'}",
        "actions": actions,
        "post_id": int(post["id"]) if post else None,
    }


def _ticket_detail(conn: sqlite3.Connection, ticket_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM support_tickets WHERE id = ?", (ticket_id,)).fetchone()
    if not row:
        return None
    ticket = dict(row)
    notes = [
        dict(note)
        for note in conn.execute(
            "SELECT id, author, body, created_at FROM support_ticket_notes WHERE ticket_id = ? ORDER BY id ASC",
            (ticket_id,),
        ).fetchall()
    ]
    ticket["notes"] = notes
    ticket["record"] = _resolve_record(conn, ticket)
    ticket["status_label"] = STATUS_LABELS.get(ticket["status"], ticket["status"])
    ticket["status_kind"] = STATUS_PILLS.get(ticket["status"], "slate")

    # Fill response templates with this ticket's context (escaped at render time).
    sender_name = (ticket.get("sender_handle") or "there").split("@")[0]
    record_summary = (
        f"Matched record {ticket.get('matched_record_id')} — {ticket.get('db_match_summary') or 'no detail recorded'}"
        if ticket.get("matched_record_id")
        else "No record matched this ticket."
    )
    filled = []
    for template in RESPONSE_TEMPLATES:
        text = (
            template["body"]
            .replace("{{ sender_name }}", sender_name)
            .replace("{{ ticket_id }}", str(ticket["id"]))
            .replace("{{ record_summary }}", record_summary)
            .replace("{{ correction_detail }}", (ticket.get("summary") or "")[:500] or "the detail you provided")
            .replace("{{ inquiry_detail }}", (ticket.get("summary") or "")[:500] or "your inquiry")
        )
        filled.append({**template, "filled": text})
    ticket["templates"] = filled
    return ticket


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@admin_bp.route("/support")
@login_required
def admin_support_list():
    _require_admin()
    status = (request.args.get("status") or "pending_review").strip()
    if status not in {"pending_review", "approved", "resolved", "rejected", "all"}:
        status = "pending_review"
    q = (request.args.get("q") or "").strip()[:100]

    conn = get_db()
    try:
        _ensure_schema(conn)
        tickets = _ticket_list(conn, status, q)
        counts = _status_counts(conn)
    finally:
        conn.close()

    return render_template(
        "admin_support.html",
        tickets=tickets,
        status=status,
        q=q,
        counts=counts,
        tabs=TAB_STATUSES,
        status_labels=STATUS_LABELS,
    )


@admin_bp.route("/support/<int:ticket_id>")
@login_required
def admin_support_detail(ticket_id: int):
    _require_admin()
    conn = get_db()
    try:
        _ensure_schema(conn)
        ticket = _ticket_detail(conn, ticket_id)
    finally:
        conn.close()
    if not ticket:
        abort(404)
    return render_template(
        "admin_support_detail.html",
        ticket=ticket,
        tabs=TAB_STATUSES,
        status_labels=STATUS_LABELS,
        valid_statuses=sorted(VALID_STATUSES),
    )


@admin_bp.route("/support/<int:ticket_id>/status", methods=["POST"])
@login_required
def admin_support_status(ticket_id: int):
    _require_admin()
    new_status = (request.form.get("status") or "").strip()
    note = (request.form.get("note") or "").strip()
    if new_status not in VALID_STATUSES:
        flash("Unknown status.", "error")
        return redirect(url_for("admin.admin_support_detail", ticket_id=ticket_id))

    conn = get_db()
    try:
        _ensure_schema(conn)
        ticket = conn.execute("SELECT id, status FROM support_tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not ticket:
            flash("Ticket not found.", "error")
            return redirect(url_for("admin.admin_support_list"))
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if new_status in {"resolved", "rejected", "closed_ignored"}:
            # Two static statements: the resolved_at COALESCE is applied only
            # when a ticket is being closed, and every value is bound.
            conn.execute(
                """
                UPDATE support_tickets
                   SET status = ?, reviewed_by = ?, reviewed_at = ?,
                       resolved_at = COALESCE(resolved_at, ?)
                 WHERE id = ?
                """,
                (new_status, current_user.username, now, now, ticket_id),
            )
        else:
            conn.execute(
                """
                UPDATE support_tickets
                   SET status = ?, reviewed_by = ?, reviewed_at = ?
                 WHERE id = ?
                """,
                (new_status, current_user.username, now, ticket_id),
            )
        if note:
            conn.execute(
                "INSERT INTO support_ticket_notes (ticket_id, author, body) VALUES (?, ?, ?)",
                (ticket_id, current_user.username, note[:4000]),
            )
        _log_admin_action(
            "support.status_changed",
            target_type="support_ticket",
            target_id=ticket_id,
            metadata={"from": ticket["status"], "to": new_status, "note": bool(note)},
            conn=conn,
        )
        conn.commit()
    finally:
        conn.close()
    flash(f"Ticket #{ticket_id} marked {STATUS_LABELS.get(new_status, new_status).lower()}.", "success")
    return redirect(url_for("admin.admin_support_detail", ticket_id=ticket_id))


@admin_bp.route("/support/<int:ticket_id>/note", methods=["POST"])
@login_required
def admin_support_note(ticket_id: int):
    _require_admin()
    body = (request.form.get("body") or "").strip()
    if not body:
        flash("Note cannot be empty.", "error")
        return redirect(url_for("admin.admin_support_detail", ticket_id=ticket_id))
    conn = get_db()
    try:
        _ensure_schema(conn)
        exists = conn.execute("SELECT 1 FROM support_tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not exists:
            flash("Ticket not found.", "error")
            return redirect(url_for("admin.admin_support_list"))
        conn.execute(
            "INSERT INTO support_ticket_notes (ticket_id, author, body) VALUES (?, ?, ?)",
            (ticket_id, current_user.username, body[:4000]),
        )
        _log_admin_action(
            "support.note_added",
            target_type="support_ticket",
            target_id=ticket_id,
            metadata={"author": current_user.username, "chars": len(body[:4000])},
            conn=conn,
        )
        conn.commit()
    finally:
        conn.close()
    flash("Internal note saved.", "success")
    return redirect(url_for("admin.admin_support_detail", ticket_id=ticket_id))


@admin_bp.route("/support/<int:ticket_id>/resend-discord", methods=["POST"])
@login_required
def admin_support_resend_discord(ticket_id: int):
    _require_admin()
    conn = get_db()
    try:
        _ensure_schema(conn)
        ticket = conn.execute("SELECT * FROM support_tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not ticket:
            flash("Ticket not found.", "error")
            return redirect(url_for("admin.admin_support_list"))
        ticket_dict = dict(ticket)
        ok = st.post_discord(ticket_dict)
        if ok:
            st.update_ticket(ticket_id, discord_notified_at=st.utcnow())
            _log_admin_action(
                "support.discord_resent",
                target_type="support_ticket",
                target_id=ticket_id,
                metadata={"at": st.utcnow()},
                conn=conn,
            )
            conn.commit()
            flash("Discord notification re-sent.", "success")
        else:
            _log_admin_action(
                "support.discord_resent_failed",
                target_type="support_ticket",
                target_id=ticket_id,
                metadata={"reason": "webhook_unavailable"},
                conn=conn,
            )
            conn.commit()
            flash("Discord notification failed. Check MB_SUPPORT_DISCORD_WEBHOOK.", "error")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_support_detail", ticket_id=ticket_id))
