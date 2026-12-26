"""Records Manager: filter, quick-edit, create, bulk-update, export, and delete.

This module intentionally works on the raw ``records`` table (individual incident
rows) while the review queue handles publication/redaction state for ``posts``.
All writes are CSRF-protected and audit-logged.
"""

from __future__ import annotations

import csv
import io
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Iterable

from flask import flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from db import get_db
from utils.auth_constants import OPERATIONS_ROLES

from blueprints.admin import _log_admin_action, admin_bp, require_role


NORMALIZATION_STATUSES = {"unmapped", "normalized", "partial"}
DATE_PARSE_STATUSES = {"ok", "partial", "failed"}
TIME_PARSE_STATUSES = {"ok", "partial", "failed"}

RECORD_TEXT_LIMITS = {
    "cfs_number": 80,
    "date": 32,
    "time": 16,
    "incident": 500,
    "incident_type": 120,
    "location": 500,
    "details": 20_000,
    "county": 120,
    "officer": 200,
    "charge_category": 120,
    "normalization_notes": 2_000,
}


def _source_get(source: Any, key: str, default: Any = "") -> Any:
    if isinstance(source, dict):
        return source.get(key, default)
    try:
        return source[key]
    except (KeyError, IndexError, TypeError):
        return default


def _clean_text(source: Any, key: str, default: str = "") -> str:
    raw = _source_get(source, key, default)
    if raw is None:
        return default
    return str(raw).strip()[: RECORD_TEXT_LIMITS.get(key, 1_000)]


def _clean_int(source: Any, key: str, default: int = 0) -> int:
    raw = _source_get(source, key, default)
    try:
        return int(str(raw).strip() or default)
    except (TypeError, ValueError):
        return 0


def _record_values(source: Any, existing: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[str]]:
    existing = existing or {}
    values = {
        "blotter_id": _clean_int(source, "blotter_id", int(_source_get(existing, "blotter_id", 0) or 0)),
        "cfs_number": _clean_text(source, "cfs_number", _source_get(existing, "cfs_number", "")),
        "date": _clean_text(source, "date", _source_get(existing, "date", "")),
        "time": _clean_text(source, "time", _source_get(existing, "time", "")),
        "incident": _clean_text(source, "incident", _source_get(existing, "incident", "")),
        "incident_type": _clean_text(source, "incident_type", _source_get(existing, "incident_type", "")),
        "location": _clean_text(source, "location", _source_get(existing, "location", "")),
        "details": _clean_text(source, "details", _source_get(existing, "details", "")),
        "county": _clean_text(source, "county", _source_get(existing, "county", "")),
        "officer": _clean_text(source, "officer", _source_get(existing, "officer", "")),
        "charge_category": _clean_text(source, "charge_category", _source_get(existing, "charge_category", "")),
        "normalization_status": str(
            _source_get(source, "normalization_status", _source_get(existing, "normalization_status", "unmapped")) or "unmapped"
        ).strip().lower()[:40],
        "normalization_notes": _clean_text(source, "normalization_notes", _source_get(existing, "normalization_notes", "")),
        "date_parse_status": str(
            _source_get(source, "date_parse_status", _source_get(existing, "date_parse_status", "ok")) or "ok"
        ).strip().lower()[:20],
        "time_parse_status": str(
            _source_get(source, "time_parse_status", _source_get(existing, "time_parse_status", "ok")) or "ok"
        ).strip().lower()[:20],
    }
    errors: list[str] = []
    if values["blotter_id"] <= 0:
        errors.append("Choose a valid source blotter.")
    if not values["date"]:
        errors.append("Incident date is required.")
    if not values["incident"]:
        errors.append("Incident description is required.")
    if not values["county"]:
        errors.append("County is required.")
    if values["normalization_status"] not in NORMALIZATION_STATUSES:
        errors.append("Normalization status is invalid.")
    if values["date_parse_status"] not in DATE_PARSE_STATUSES:
        errors.append("Date parse status is invalid.")
    if values["time_parse_status"] not in TIME_PARSE_STATUSES:
        errors.append("Time parse status is invalid.")
    return values, errors


def _records_filter_args() -> dict[str, str]:
    return {
        "q": (request.args.get("q") or "").strip()[:120],
        "county": (request.args.get("county") or "").strip()[:120],
        "date_from": (request.args.get("date_from") or "").strip()[:32],
        "date_to": (request.args.get("date_to") or "").strip()[:32],
        "incident_type": (request.args.get("incident_type") or "").strip()[:120],
        "normalization_status": (request.args.get("normalization_status") or "").strip()[:40],
        "blotter_id": (request.args.get("blotter_id") or "").strip()[:40],
    }


def _records_where(filters: dict[str, str]) -> tuple[str, list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    q = filters.get("q", "")
    if q:
        like = f"%{q}%"
        where.append(
            "(r.incident LIKE ? OR r.county LIKE ? OR r.location LIKE ? "
            "OR r.normalized_charge LIKE ? OR r.cfs_number LIKE ? OR r.officer LIKE ?)"
        )
        params.extend([like, like, like, like, like, like])
    if filters.get("county"):
        where.append("r.county = ?")
        params.append(filters["county"])
    if filters.get("date_from"):
        where.append("date(r.date) >= date(?)")
        params.append(filters["date_from"])
    if filters.get("date_to"):
        where.append("date(r.date) <= date(?)")
        params.append(filters["date_to"])
    if filters.get("incident_type"):
        where.append("r.incident_type = ?")
        params.append(filters["incident_type"])
    if filters.get("normalization_status"):
        where.append("COALESCE(r.normalization_status, 'unmapped') = ?")
        params.append(filters["normalization_status"])
    if filters.get("blotter_id"):
        where.append("r.blotter_id = ?")
        params.append(int(filters["blotter_id"]))
    return ("WHERE " + " AND ".join(where) if where else ""), params


def _records_base_from() -> str:
    return "FROM records r LEFT JOIN blotters b ON b.id = r.blotter_id"


def _record_public(row: Any) -> dict[str, Any]:
    keys = (
        "id", "blotter_id", "cfs_number", "date", "time", "incident", "incident_type",
        "location", "details", "county", "officer", "charge_category",
        "normalization_status", "normalization_notes", "date_parse_status",
        "time_parse_status",
    )
    return {key: row[key] if key in row.keys() else None for key in keys}


def _record_options(conn: Any) -> dict[str, Any]:
    counties = [
        row[0] for row in conn.execute(
            "SELECT DISTINCT TRIM(county) FROM records WHERE TRIM(COALESCE(county, '')) <> '' ORDER BY county LIMIT 200"
        )
    ]
    types = [
        row[0] for row in conn.execute(
            "SELECT DISTINCT COALESCE(NULLIF(TRIM(incident_type), ''), 'Unspecified') FROM records "
            "ORDER BY incident_type LIMIT 200"
        )
    ]
    statuses = [
        {"value": row[0] or "unmapped", "count": int(row[1])}
        for row in conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(normalization_status), ''), 'unmapped') AS status, COUNT(*) "
            "FROM records GROUP BY status ORDER BY COUNT(*) DESC, status ASC"
        )
    ]
    blotters = [
        {"id": int(row[0]), "filename": row[1] or "", "county": row[2] or ""}
        for row in conn.execute(
            "SELECT id, filename, county FROM blotters ORDER BY upload_date DESC, id DESC LIMIT 300"
        )
    ]
    return {"counties": counties, "types": types, "statuses": statuses, "blotters": blotters}


def _records_page_args() -> tuple[dict[str, str], int, int, str]:
    filters = _records_filter_args()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = min(200, max(10, int(request.args.get("per_page", 50))))
    except (TypeError, ValueError):
        per_page = 50
    query = urllib.parse.urlencode({key: value for key, value in filters.items() if value})
    return filters, page, per_page, query


@admin_bp.route("/operations/records")
@login_required
@require_role(*OPERATIONS_ROLES)
def admin_records_manager():
    conn = get_db()
    try:
        filters, page, per_page, filter_query = _records_page_args()
        where_sql, params = _records_where(filters)
        base_from = _records_base_from()

        total = int(conn.execute(
            f"SELECT COUNT(*) {base_from} {where_sql}", params
        ).fetchone()[0])
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        offset = (page - 1) * per_page

        rows = conn.execute(
            f"""
            SELECT r.id, r.blotter_id, r.cfs_number, r.date, r.time, r.incident,
                   r.incident_type, r.location, r.county, r.officer, r.charge_category,
                   r.normalization_status, r.normalization_notes,
                   r.date_parse_status, r.time_parse_status,
                   b.filename AS blotter_filename, b.county AS blotter_county
            {base_from}
            {where_sql}
            ORDER BY r.date DESC, r.id DESC
            LIMIT ? OFFSET ?
            """,
            params + [per_page, offset],
        ).fetchall()

        summary = conn.execute(
            f"""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN COALESCE(normalization_status, '') = 'normalized' THEN 1 ELSE 0 END) AS normalized,
                   SUM(CASE WHEN COALESCE(normalization_status, '') = 'partial' THEN 1 ELSE 0 END) AS partial,
                   SUM(CASE WHEN COALESCE(normalization_status, '') = 'unmapped' THEN 1 ELSE 0 END) AS unmapped
            {base_from}
            {where_sql}
            """,
            params,
        ).fetchone()
        options = _record_options(conn)
    finally:
        conn.close()

    page_query = f"?{filter_query}" if filter_query else ""
    return render_template(
        "admin_records_manager.html",
        rows=rows,
        total=total,
        page=page,
        pages=pages,
        per_page=per_page,
        filters=filters,
        filter_query=filter_query,
        page_query=page_query,
        summary=summary,
        options=options,
        now=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


@admin_bp.route("/operations/records/export.csv")
@login_required
@require_role(*OPERATIONS_ROLES)
def admin_record_export():
    filters, _, _, _ = _records_page_args()
    where_sql, params = _records_where(filters)
    conn = get_db()
    try:
        rows = conn.execute(
            f"""
            SELECT r.id, r.date, r.time, r.county, r.incident, r.incident_type,
                   r.normalization_status, r.blotter_id, r.cfs_number
            {_records_base_from()}
            {where_sql}
            ORDER BY r.date DESC, r.id DESC
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "id", "date", "time", "county", "incident", "incident_type",
        "normalization_status", "blotter_id", "cfs_number",
    ])
    for row in rows:
        writer.writerow([row[key] for key in (
            "id", "date", "time", "county", "incident", "incident_type",
            "normalization_status", "blotter_id", "cfs_number",
        )])
    from flask import Response

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="mtblotter-records.csv"'},
    )


@admin_bp.route("/operations/records/create", methods=["POST"])
@login_required
@require_role(*OPERATIONS_ROLES)
def admin_record_create():
    values, errors = _record_values(request.form)
    if errors:
        for error in errors:
            flash(error, "error")
        return redirect(url_for("admin.admin_records_manager"))

    conn = get_db()
    try:
        blotter = conn.execute("SELECT id FROM blotters WHERE id = ?", (values["blotter_id"],)).fetchone()
        if not blotter:
            flash("Choose a valid source blotter.", "error")
            return redirect(url_for("admin.admin_records_manager"))
        cursor = conn.execute(
            """
            INSERT INTO records (
                blotter_id, cfs_number, date, time, incident, incident_type, location,
                details, county, officer, charge_category, normalization_status,
                normalization_notes, date_parse_status, time_parse_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                values["blotter_id"], values["cfs_number"], values["date"], values["time"],
                values["incident"], values["incident_type"], values["location"], values["details"],
                values["county"], values["officer"], values["charge_category"],
                values["normalization_status"], values["normalization_notes"],
                values["date_parse_status"], values["time_parse_status"],
            ),
        )
        record_id = int(cursor.lastrowid)
        _log_admin_action(
            "record.created",
            target_type="record",
            target_id=record_id,
            metadata={
                "blotter_id": values["blotter_id"],
                "county": values["county"],
                "incident": values["incident"][:200],
            },
            conn=conn,
        )
        conn.commit()
        flash(f"Record #{record_id} created.", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_records_manager"))


@admin_bp.route("/api/records/<int:record_id>", methods=["GET", "POST"])
@login_required
@require_role(*OPERATIONS_ROLES)
def admin_record_api(record_id: int):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
        if row is None:
            return jsonify({"ok": False, "error": "record_not_found"}), 404

        if request.method == "GET":
            return jsonify({"ok": True, "record": _record_public(row)})

        payload = request.get_json(silent=True)
        if payload is None:
            payload = request.form
        values, errors = _record_values(payload, dict(row) if row else None)
        if errors:
            return jsonify({"ok": False, "errors": errors}), 400

        blotter = conn.execute("SELECT id FROM blotters WHERE id = ?", (values["blotter_id"],)).fetchone()
        if not blotter:
            return jsonify({"ok": False, "errors": ["Choose a valid source blotter."]}), 400

        before = _record_public(row)
        conn.execute(
            """
            UPDATE records SET
                blotter_id = ?, cfs_number = ?, date = ?, time = ?, incident = ?,
                incident_type = ?, location = ?, details = ?, county = ?, officer = ?,
                charge_category = ?, normalization_status = ?, normalization_notes = ?,
                date_parse_status = ?, time_parse_status = ?
            WHERE id = ?
            """,
            (
                values["blotter_id"], values["cfs_number"], values["date"], values["time"],
                values["incident"], values["incident_type"], values["location"], values["details"],
                values["county"], values["officer"], values["charge_category"],
                values["normalization_status"], values["normalization_notes"],
                values["date_parse_status"], values["time_parse_status"], record_id,
            ),
        )
        changed = [key for key, value in values.items() if str(before.get(key)) != str(value)]
        _log_admin_action(
            "record.updated",
            target_type="record",
            target_id=record_id,
            metadata={"changed_fields": changed, "blotter_id": values["blotter_id"]},
            conn=conn,
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
        return jsonify({"ok": True, "record": _record_public(updated)})
    finally:
        conn.close()


@admin_bp.route("/operations/records/<int:record_id>/delete", methods=["POST"])
@login_required
@require_role(*OPERATIONS_ROLES)
def admin_record_delete(record_id: int):
    conn = get_db()
    try:
        row = conn.execute("SELECT id, county, incident FROM records WHERE id = ?", (record_id,)).fetchone()
        if row is None:
            flash("Record not found.", "error")
            return redirect(url_for("admin.admin_records_manager"))
        conn.execute("DELETE FROM records WHERE id = ?", (record_id,))
        _log_admin_action(
            "record.deleted",
            target_type="record",
            target_id=record_id,
            metadata={"county": row["county"], "incident": row["incident"][:200]},
            conn=conn,
        )
        conn.commit()
        flash(f"Record #{record_id} deleted.", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_records_manager"))


@admin_bp.route("/operations/records/bulk", methods=["POST"])
@login_required
@require_role(*OPERATIONS_ROLES)
def admin_record_bulk():
    action = (request.form.get("action") or "").strip()
    raw_ids: list[str] = []
    for value in request.form.getlist("ids"):
        raw_ids.extend(str(value).split(","))
    try:
        ids = sorted({int(value) for value in raw_ids if str(value).strip().isdigit()})
    except ValueError:
        ids = []
    if not ids:
        flash("Select at least one record.", "error")
        return redirect(url_for("admin.admin_records_manager"))
    placeholders = ", ".join("?" for _ in ids)

    conn = get_db()
    try:
        if action == "set_normalization":
            status = (request.form.get("status") or "").strip().lower()
            if status not in NORMALIZATION_STATUSES:
                flash("Invalid normalization status.", "error")
                return redirect(url_for("admin.admin_records_manager"))
            conn.execute(
                f"UPDATE records SET normalization_status = ? WHERE id IN ({placeholders})",
                [status, *ids],
            )
            _log_admin_action(
                "records.bulk_normalization",
                target_type="records",
                target_id=",".join(str(value) for value in ids[:100]),
                metadata={"status": status, "count": len(ids)},
                conn=conn,
            )
            conn.commit()
            flash(f"Updated normalization status for {len(ids)} record(s).", "success")
        elif action == "delete":
            conn.execute(f"DELETE FROM records WHERE id IN ({placeholders})", ids)
            _log_admin_action(
                "records.bulk_delete",
                target_type="records",
                target_id=",".join(str(value) for value in ids[:100]),
                metadata={"count": len(ids)},
                conn=conn,
            )
            conn.commit()
            flash(f"Deleted {len(ids)} record(s).", "success")
        else:
            flash("Unknown bulk action.", "error")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_records_manager"))
