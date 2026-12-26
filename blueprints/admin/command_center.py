from __future__ import annotations

import os
import re
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import config

from flask import jsonify, redirect, render_template, url_for
from flask_login import login_required

from services.agents.mission_control import build_snapshot, recent_events
from services.agents.registry import build_registry
from services.agents.status import system_snapshot
from blueprints.admin import admin_bp, require_role
from blueprints.admin.agents import _agent_snapshot
from db import connect_db, get_db
from utils.auth_constants import ADMIN_ACCESS_ROLES

_PIPELINE_STAGES = ['extract', 'parse', 'summarize', 'publish']


def _db():
    return connect_db(timeout_seconds=1.0, busy_timeout_ms=1000)


def _pipeline_jobs() -> list[dict]:
    try:
        conn = _db()
        rows = conn.execute(
            """
            SELECT
                ij.id,
                ij.status,
                ij.retry_count,
                ij.last_error,
                ij.started_at,
                ij.finished_at,
                sd.filename,
                sd.source_type
            FROM ingestion_jobs ij
            LEFT JOIN source_documents sd ON sd.id = ij.source_document_id
            ORDER BY ij.id DESC
            LIMIT 20
            """
        ).fetchall()

        ids = [r['id'] for r in rows]
        event_rows = []
        if ids:
            placeholders = ','.join('?' * len(ids))
            event_rows = conn.execute(
                f"""
                SELECT ingestion_job_id, stage, status
                FROM pipeline_events
                WHERE ingestion_job_id IN ({placeholders})
                ORDER BY id ASC
                """,
                ids,
            ).fetchall()
        conn.close()
    except sqlite3.Error:
        return []

    stages_by_job: dict[int, list[str]] = {}
    for er in event_rows:
        jid = er['ingestion_job_id']
        stage = er['stage'] or ''
        if jid not in stages_by_job:
            stages_by_job[jid] = []
        if stage and stage not in stages_by_job[jid]:
            stages_by_job[jid].append(stage)

    now = datetime.now(timezone.utc)
    jobs = []
    for row in rows:
        jid = int(row['id'])
        started_at = row['started_at'] or ''
        age_s = 0
        if started_at:
            try:
                raw = started_at.strip().replace('Z', '+00:00')
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age_s = int((now - dt).total_seconds())
            except (ValueError, TypeError):
                pass

        filename = (row['filename'] or '').strip() or f'job-{jid}'
        stages_done = stages_by_job.get(jid, [])

        jobs.append({
            'id': jid,
            'filename': filename,
            'source_type': row['source_type'] or '',
            'status': row['status'] or 'unknown',
            'stages_done': stages_done,
            'retry_count': int(row['retry_count'] or 0),
            'last_error': (row['last_error'] or '')[:120],
            'started_at': started_at,
            'finished_at': row['finished_at'] or '',
            'age_s': age_s,
        })
    return jobs


def _alert_rollup(conn: sqlite3.Connection) -> dict:
    try:
        rollup = {
            'ingestion': conn.execute(
                "SELECT COUNT(*) FROM ingestion_source_alerts WHERE state = 'open'"
            ).fetchone()[0],
            'courts': conn.execute(
                "SELECT COUNT(*) FROM court_source_alerts WHERE state = 'open'"
            ).fetchone()[0],
            'meetings': conn.execute(
                "SELECT COUNT(*) FROM meeting_source_alerts WHERE state = 'open'"
            ).fetchone()[0],
        }
        rollup['total'] = rollup['ingestion'] + rollup['courts'] + rollup['meetings']
        return rollup
    except sqlite3.Error:
        return {'ingestion': 0, 'courts': 0, 'meetings': 0, 'total': 0}


def _source_coverage_snapshot(conn: sqlite3.Connection) -> dict:
    import app as _app_module

    try:
        coverage = _app_module._build_source_coverage_dashboard(conn)
    except Exception:
        return {'summary': {}, 'entries': []}
    return {
        'summary': coverage.get('summary') or {},
        'entries': [
            {
                'agency': entry.get('agency') or '',
                'category': entry.get('category') or '',
                'freshness': entry.get('freshness') or '',
                'freshness_tone': entry.get('freshness_tone') or 'slate',
            }
            for entry in (coverage.get('entries') or [])[:5]
        ],
    }


def _stats() -> dict:
    try:
        conn = get_db()
        total_records = conn.execute('SELECT COUNT(*) FROM records').fetchone()[0]
        total_blotters = conn.execute('SELECT COUNT(*) FROM blotters').fetchone()[0]
        today_records = conn.execute(
            "SELECT COUNT(*) FROM records WHERE created_at >= date('now')"
        ).fetchone()[0]
        failed_24h = conn.execute(
            "SELECT COUNT(*) FROM ingestion_jobs WHERE status='failed'"
            " AND started_at >= datetime('now','-1 day')"
        ).fetchone()[0]
        total_counties = conn.execute(
            'SELECT COUNT(DISTINCT county) FROM records'
        ).fetchone()[0]
        alert_rollup = _alert_rollup(conn)
        source_coverage = _source_coverage_snapshot(conn)
        conn.close()
    except sqlite3.Error:
        return {
            'total_records': 0,
            'total_blotters': 0,
            'today_records': 0,
            'failed_24h': 0,
            'total_counties': 0,
            'alert_rollup': {'ingestion': 0, 'courts': 0, 'meetings': 0, 'total': 0},
            'source_coverage': {'summary': {}, 'entries': []},
        }
    return {
        'total_records': total_records,
        'total_blotters': total_blotters,
        'today_records': today_records,
        'failed_24h': failed_24h,
        'total_counties': total_counties,
        'alert_rollup': alert_rollup,
        'source_coverage': source_coverage,
    }


def _build_feed() -> dict:
    now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    try:
        conn = _db()
        snapshot = build_snapshot(conn)
        hermes_agents = snapshot.get('agents', [])
        events = recent_events(conn, limit=40)
        conn.close()
    except Exception:
        hermes_agents = []
        events = []

    clean_events = []
    for ev in events:
        clean_events.append({
            'id': ev.get('id'),
            'agent_id': ev.get('agent_id') or '',
            'event_type': ev.get('event_type') or '',
            'state': ev.get('state') or '',
            'message': (ev.get('message') or '')[:200],
            'tool_name': ev.get('tool_name') or '',
            'created_at': ev.get('created_at') or '',
        })

    oc = _agent_snapshot()
    openclaw_agents = [
        {
            'name': name,
            'status': info.get('status', 'unknown'),
            'last_seen': info.get('last_seen', ''),
            'last_msg': info.get('last_msg', ''),
        }
        for name, info in (oc.get('agents') or {}).items()
    ]

    sys = system_snapshot()
    services_raw = sys.get('services') or []
    services: dict[str, dict] = {}
    if isinstance(services_raw, list):
        for svc in services_raw:
            if isinstance(svc, dict):
                label = svc.get('label') or svc.get('service') or 'unknown'
                active = svc.get('active', False)
                services[label] = {'status': 'active' if active else 'inactive'}
    elif isinstance(services_raw, dict):
        services = {k: v for k, v in services_raw.items()}

    queues = sys.get('queues') or []
    queue_depth = 0
    if isinstance(queues, list):
        queue_depth = sum(int(q.get('count', 0) or 0) for q in queues if isinstance(q, dict))

    return {
        'captured_at': now_iso,
        'hermes_agents': hermes_agents,
        'openclaw_agents': openclaw_agents,
        'recent_events': clean_events,
        'pipeline_jobs': _pipeline_jobs(),
        'system': {
            'services': services,
            'queue_depth': queue_depth,
            'alerts': sys.get('alerts', []),
        },
        'stats': _stats(),
    }


@admin_bp.route('/hub')
@login_required
@require_role(*ADMIN_ACCESS_ROLES)
def admin_hub():
    """Backwards-compat redirect — /admin/hub was merged into /admin/dashboard."""
    return redirect(url_for('admin.admin_dashboard'), code=301)


@admin_bp.route('/operations/live')
@login_required
@require_role(*ADMIN_ACCESS_ROLES)
def admin_command_center():
    return render_template('admin_command_center.html')


@admin_bp.route("/operations/command-center/runbook")
@admin_bp.route("/operations/runbook")
@login_required
@require_role(*ADMIN_ACCESS_ROLES)
def admin_command_center_runbook():
    return render_template('admin_mission_control_runbook.html')


@admin_bp.route('/api/command-center/feed')
@login_required
@require_role(*ADMIN_ACCESS_ROLES)
def admin_command_center_feed():
    return jsonify(_build_feed())




_DENVER = ZoneInfo("America/Denver")


def _denver_day_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(_DENVER)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _utc_sql(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_int(value: int) -> str:
    return f"{int(value):,}"


def _log_tail(path: str, max_bytes: int = 200_000, max_lines: int = 40) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            chunk = handle.read()
        return [line for line in chunk.splitlines() if line.strip()][-max_lines:]
    except OSError:
        return []


def _log_health(path: str, label: str) -> dict[str, object]:
    lines = _log_tail(path)
    if not lines:
        return {"label": label, "tone": "slate", "detail": "No log file or output yet.", "at": None, "age_s": None}
    try:
        modified = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc)
    except OSError:
        modified = datetime.now(timezone.utc)
    age_s = max(0, int((datetime.now(timezone.utc) - modified).total_seconds()))
    errors = [
        line for line in lines
        if re.search(r"\b(error|exception|traceback|fatal|failed)\b", line, re.I)
    ]
    if errors:
        tone = "red"
        detail = errors[-1][:240]
    elif age_s > 6 * 3600:
        tone = "amber"
        detail = lines[-1][:240]
    else:
        tone = "green"
        detail = lines[-1][:240]
    return {
        "label": label,
        "tone": tone,
        "detail": detail,
        "at": modified.isoformat(timespec="seconds"),
        "age_s": age_s,
    }


def _job_health(conn: sqlite3.Connection, job_name: str, label: str) -> dict[str, object]:
    rows = _rows(
        conn,
        """
        SELECT status, exit_code, finished_at, last_output_excerpt
          FROM scheduled_job_runs
         WHERE job_name = ?
         ORDER BY id DESC
         LIMIT 1
        """,
        (job_name,),
    )
    row = rows[0] if rows else None
    if not row:
        return {"label": label, "tone": "slate", "detail": "No recorded run.", "at": None, "age_s": None}
    status = (row["status"] or "unknown").lower()
    if status in {"success", "completed", "ok"}:
        tone = "green"
    elif status in {"failed", "error", "cancelled"}:
        tone = "red"
    else:
        tone = "amber"
    detail = (row["last_output_excerpt"] or f"status {status}").strip().splitlines()
    detail = detail[-1][:240] if detail else f"status {status}"
    return {
        "label": label,
        "tone": tone,
        "detail": detail,
        "at": row["finished_at"] or None,
        "age_s": None,
    }


def _fb_health(conn: sqlite3.Connection) -> dict[str, object]:
    rows = _rows(
        conn,
        """
        SELECT id, status, posted_at, last_error
          FROM facebook_post_queue
         ORDER BY COALESCE(posted_at, created_at) DESC, id DESC
         LIMIT 1
        """,
    )
    row = rows[0] if rows else None
    if not row:
        return {"label": "Facebook poster", "tone": "slate", "detail": "No queue activity yet.", "at": None, "age_s": None}
    status = (row["status"] or "unknown").lower()
    if status == "posted":
        tone, detail = "green", f"Posted queue #{row['id']}"
    elif status in {"failed", "error"}:
        tone, detail = "red", (row["last_error"] or f"Queue #{row['id']} failed")[:240]
    else:
        tone, detail = "amber", f"Queue #{row['id']} is {status}"
    return {"label": "Facebook poster", "tone": tone, "detail": detail, "at": row["posted_at"] or None, "age_s": None}


def _scalar(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    except sqlite3.Error:
        return 0


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def _dashboard_stats(conn: sqlite3.Connection) -> dict[str, object]:
    today = datetime.now(_DENVER).date().isoformat()
    start_utc, end_utc = _denver_day_bounds()
    start_sql, end_sql = _utc_sql(start_utc), _utc_sql(end_utc)

    total_records = _scalar(conn, "SELECT COUNT(*) FROM records")
    today_arrests = _scalar(
        conn,
        """
        SELECT COUNT(*) FROM records
         WHERE date = ?
           AND (LOWER(COALESCE(incident, '')) LIKE '%arrest%'
                OR LOWER(COALESCE(incident_type, '')) LIKE '%arrest%')
        """,
        (today,),
    )
    today_bookings = _scalar(
        conn,
        "SELECT COUNT(*) FROM jail_bookings WHERE date(booking_at) = ?",
        (today,),
    )
    active_warrants = _scalar(
        conn,
        """
        SELECT COUNT(*) FROM warrants
         WHERE LOWER(COALESCE(status, '')) = 'active'
           AND (resolved_at IS NULL OR TRIM(resolved_at) = '')
        """
    )
    pending_tickets = _scalar(
        conn,
        "SELECT COUNT(*) FROM support_tickets WHERE status = 'pending_review'"
    )
    counties_24h = _scalar(
        conn,
        """
        SELECT COUNT(DISTINCT county) FROM county_inventory
         WHERE refreshed_at IS NOT NULL
           AND datetime(refreshed_at) >= datetime('now', '-24 hours')
        """
    )
    return {
        "total_records": total_records,
        "today_arrests": today_arrests,
        "today_bookings": today_bookings,
        "active_warrants": active_warrants,
        "pending_tickets": pending_tickets,
        "counties_24h": counties_24h,
        "today": today,
        "today_label": datetime.now(_DENVER).strftime("%a, %b %d, %Y"),
    }


def _activity_feed(conn: sqlite3.Connection, limit: int = 18) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for row in _rows(
        conn,
        """
        SELECT id, incident, county, incident_type, date, created_at
          FROM records
         ORDER BY id DESC
         LIMIT 12
        """,
    ):
        items.append({
            "kind": "record",
            "title": (row["incident"] or "Record")[:240],
            "meta": f"{row['county'] or 'Unknown county'} · {row['incident_type'] or 'Record'}",
            "at": row["created_at"] or row["date"] or "",
        })
    for row in _rows(
        conn,
        """
        SELECT id, sender_handle, summary, status, created_at
          FROM support_tickets
         ORDER BY id DESC
         LIMIT 10
        """,
    ):
        items.append({
            "kind": "ticket",
            "title": (row["summary"] or "Support ticket")[:240],
            "meta": f"Ticket #{row['id']} · {row['status'] or 'open'}",
            "at": row["created_at"] or "",
        })
    for row in _rows(
        conn,
        """
        SELECT id, job_name, status, started_at, last_error
          FROM scheduled_job_runs
         WHERE status IN ('failed', 'error')
         ORDER BY id DESC
         LIMIT 10
        """,
    ):
        items.append({
            "kind": "error",
            "title": f"Job failed: {row['job_name'] or 'scheduled job'}",
            "meta": (row["last_error"] or "See logs")[:240],
            "at": row["started_at"] or "",
        })
    for row in _rows(
        conn,
        """
        SELECT id, status, started_at, last_error
          FROM ingestion_jobs
         WHERE status IN ('failed', 'error')
         ORDER BY id DESC
         LIMIT 10
        """,
    ):
        items.append({
            "kind": "error",
            "title": f"Ingestion job failed: #{row['id']}",
            "meta": (row["last_error"] or "See logs")[:240],
            "at": row["started_at"] or "",
        })
    items.sort(key=lambda item: item.get("at") or "", reverse=True)
    return items[:limit]


def _health_rows(conn: sqlite3.Connection) -> list[dict[str, object]]:
    integrity = "unknown"
    try:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
    except sqlite3.Error:
        pass
    db_path = str(getattr(config, "DB_PATH", "") or "")
    try:
        db_size = os.path.getsize(db_path) if db_path else 0
    except OSError:
        db_size = 0
    try:
        disk = shutil.disk_usage(os.path.dirname(db_path) or "/")
        disk_free = disk.free
        disk_total = disk.total
    except OSError:
        disk_free = disk_total = 0
    rows = [
        _job_health(conn, "run_all_scrapers", "County scrapers / ingestion"),
        _log_health("/opt/montanablotter/logs/mail.log", "Mail triage (fetch_mail.py)"),
        _log_health("/opt/montanablotter/logs/support_triage.log", "Discord / support triage"),
        _fb_health(conn),
        {
            "label": "SQLite / disk",
            "tone": "green" if integrity == "ok" else "red",
            "detail": f"Integrity: {integrity} · {db_size / 1048576:.1f} MB DB · {disk_free / 1048576:.1f} MB free",
            "at": None,
            "age_s": None,
        },
    ]
    return rows


def _module_cards(conn: sqlite3.Connection) -> list[dict[str, object]]:
    try:
        blotters = int(conn.execute("SELECT COUNT(*) FROM blotters").fetchone()[0])
    except sqlite3.Error:
        blotters = 0
    try:
        pending_tickets = int(conn.execute(
            "SELECT COUNT(*) FROM support_tickets WHERE status = 'pending_review'"
        ).fetchone()[0])
    except sqlite3.Error:
        pending_tickets = 0
    try:
        queue_total = int(conn.execute("SELECT COUNT(*) FROM facebook_post_queue").fetchone()[0])
    except sqlite3.Error:
        queue_total = 0
    try:
        partners = int(conn.execute("SELECT COUNT(*) FROM b2b_partners").fetchone()[0])
    except sqlite3.Error:
        partners = 0
    try:
        db_path = str(getattr(config, "DB_PATH", "") or "")
        backup_dir = os.path.join(os.path.dirname(db_path), "backups") if db_path else "/opt/montanablotter/backups"
        backups = len([name for name in os.listdir(backup_dir) if name.endswith(".db")])
    except OSError:
        backups = 0
    return [
        {"label": "Records", "href": "/admin/operations/records", "meta": "Quick-edit, bulk, export, delete", "accent": "blue"},
        {"label": "Blotters", "href": "/admin/operations/blotters", "meta": f"{blotters:,} source files", "accent": "blue"},
        {"label": "Ingestion", "href": "/admin/operations/ingestion", "meta": "Jobs, retries, source alerts", "accent": "amber"},
        {"label": "Support Triage", "href": "/admin/support", "meta": f"{pending_tickets:,} pending ticket{'s' if pending_tickets != 1 else ''}", "accent": "purple"},
        {"label": "Social & Meta", "href": "/admin/content/social/poster", "meta": f"{queue_total:,} queue row{'s' if queue_total != 1 else ''}", "accent": "sky"},
        {"label": "Site & B2B", "href": "/admin/system/site", "meta": f"{partners:,} partner{'s' if partners != 1 else ''}", "accent": "green"},
        {"label": "Health & Backups", "href": "/admin/system/health", "meta": f"{backups:,} backup{'s' if backups != 1 else ''}", "accent": "slate"},
        {"label": "Audit Log", "href": "/admin/system/audit", "meta": "Destructive and config changes", "accent": "red"},
        {"label": "Users", "href": "/admin/system/users", "meta": "Admin access and roles", "accent": "muted"},
    ]


@admin_bp.route("/command-center")
@login_required
@require_role(*ADMIN_ACCESS_ROLES)
def admin_newsroom_command_center():
    conn = get_db()
    try:
        stats = _dashboard_stats(conn)
        health = _health_rows(conn)
        activity = _activity_feed(conn)
        modules = _module_cards(conn)
    finally:
        conn.close()
    return render_template(
        "admin_newsroom.html",
        stats=stats,
        health=health,
        activity=activity,
        modules=modules,
        now=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


@admin_bp.route("/api/command-center/dashboard")
@login_required
@require_role(*ADMIN_ACCESS_ROLES)
def admin_newsroom_command_center_api():
    conn = get_db()
    try:
        return jsonify({
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "stats": _dashboard_stats(conn),
            "health": _health_rows(conn),
            "activity": _activity_feed(conn, limit=18),
        })
    finally:
        conn.close()


@admin_bp.route('/api/agents/registry')
@login_required
@require_role(*ADMIN_ACCESS_ROLES)
def admin_agents_registry():
    return jsonify(build_registry())
