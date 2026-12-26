"""System health, log tailing, crontab inspection, backups, and audit context.

Routes (all under ``/admin``):
  GET  /system/health                dashboard: DB integrity, log viewer, crontab, backups, recent audit
  POST /system/health/backup         safe SQLite .backup (requires confirmation)
  GET  /system/health/backups/<file> download an allowlisted backup
  GET  /admin/api/health/logs        JSON log tail (authenticated)

Backup uses SQLite's online backup API (``Connection.backup``), which is
consistent with concurrent writers and never copies a hot WAL by file copy.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flask import (
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user, login_required

import config
from db import get_db
from blueprints.admin import _log_admin_action, admin_bp
from services.ops.cron_introspection import parse_crontab

PROJECT_ROOT = Path("/opt/montanablotter")
BACKUP_DIR = PROJECT_ROOT / "backups"
CRONTAB_FILE = PROJECT_ROOT / "crontab.txt"

LOG_SOURCES: dict[str, dict[str, str]] = {
    "gunicorn": {"label": "App server (gunicorn)", "path": str(PROJECT_ROOT / "logs/gunicorn.log")},
    "error": {"label": "App errors", "path": str(PROJECT_ROOT / "logs/error.log")},
    "mail": {"label": "Mail triage", "path": str(PROJECT_ROOT / "logs/mail.log")},
    "facebook": {"label": "Facebook poster", "path": str(PROJECT_ROOT / "logs/daily_roster_fb.log")},
    "jail": {"label": "Jail booking ingestion", "path": str(PROJECT_ROOT / "logs/jail_booking_ingest.log")},
    "court": {"label": "Court refresh", "path": str(PROJECT_ROOT / "logs/court_refresh.log")},
    "bail": {"label": "Bail outreach", "path": str(PROJECT_ROOT / "logs/bail_outreach_cadence.log")},
    "backup": {"label": "Backups", "path": str(PROJECT_ROOT / "logs/backup.log")},
    "health": {"label": "Healthcheck", "path": str(PROJECT_ROOT / "logs/healthcheck.log")},
    "ingest": {"label": "Agendas ingest", "path": str(PROJECT_ROOT / "logs/agendas_ingest.log")},
}

LEVELS = ("ERROR", "FATAL", "WARNING", "WARN", "INFO", "DEBUG")
LEVEL_PATTERN = re.compile(r"\b(" + "|".join(LEVELS) + r")\b")
LEVEL_ORDER = {"FATAL": 0, "ERROR": 1, "WARNING": 2, "WARN": 2, "INFO": 3, "DEBUG": 4}
DEFAULT_LEVEL_ORDER = {"ERROR": 0, "WARNING": 1, "INFO": 2, "DEBUG": 3}


def _require_admin():
    if not current_user.is_authenticated:
        abort(401)
    if not getattr(current_user, "can_access_admin", False):
        abort(403)


def _ensure_backup_dir() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    # Backups contain the full public-record database; keep them owner-only.
    try:
        BACKUP_DIR.chmod(0o700)
    except OSError:
        pass
    return BACKUP_DIR


def _db_path() -> str:
    return str(getattr(config, "DB_PATH", PROJECT_ROOT / "blotter.db"))


def _tail_lines(path: str, max_bytes: int = 1_048_576, limit: int = 200) -> list[str]:
    """Read the tail of a log file without loading a multi-GB file into memory."""
    file_path = Path(path)
    if not file_path.exists():
        return []
    try:
        size = file_path.stat().st_size
        with file_path.open("rb") as handle:
            if size <= max_bytes:
                handle.seek(0)
            else:
                handle.seek(size - max_bytes)
                # Avoid starting mid-line.
                handle.readline()
            raw = handle.read()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()[-max(1, limit) :]
    return lines


def _level_of(line: str) -> str:
    match = LEVEL_PATTERN.search(line[:200])
    if not match:
        return "INFO"
    token = match.group(1)
    return "WARNING" if token == "WARN" else token


def _filtered_logs(
    lines: list[str], level: str, query: str
) -> tuple[list[dict[str, str]], int]:
    level = (level or "ALL").upper()
    query = (query or "").strip().lower()
    out: list[dict[str, str]] = []
    for line in lines:
        if level != "ALL" and _level_of(line) != level:
            continue
        if query and query not in line.lower():
            continue
        out.append({"line": line, "level": _level_of(line)})
    return out, len(lines)


def _backup_files() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(path: Path, kind: str) -> None:
        try:
            if not path.is_file():
                return
            stat = path.stat()
        except OSError:
            return
        if path.name in seen:
            return
        seen.add(path.name)
        items.append(
            {
                "name": path.name,
                "path": str(path),
                "size": int(stat.st_size),
                "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                "kind": kind,
            }
        )

    if BACKUP_DIR.exists():
        for path in sorted(BACKUP_DIR.glob("*.db"), reverse=True)[:200]:
            add(path, "online backup")
    for path in sorted(PROJECT_ROOT.glob("blotter.db.backup.*"), reverse=True)[:200]:
        add(path, "legacy file copy")
    items.sort(key=lambda item: item["modified"], reverse=True)
    return items


def _create_backup() -> dict[str, Any]:
    target_dir = _ensure_backup_dir()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"blotter-{stamp}.db"
    if target.exists():
        target = target_dir / f"blotter-{stamp}-{os.getpid()}.db"

    source_path = _db_path()
    source = sqlite3.connect(source_path)
    destination = sqlite3.connect(str(target))
    try:
        with destination:
            source.backup(destination)
        integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
        size = target.stat().st_size
    finally:
        destination.close()
        source.close()
    if integrity != "ok":
        target.unlink(missing_ok=True)
        raise RuntimeError(f"Backup failed integrity check: {integrity}")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return {"path": str(target), "size": int(size), "integrity": integrity, "name": target.name}


def _db_health() -> dict[str, Any]:
    path = _db_path()
    result: dict[str, Any] = {"path": path, "exists": os.path.exists(path)}
    if not result["exists"]:
        return result
    try:
        stat = os.stat(path)
        result["size"] = int(stat.st_size)
        result["wal_size"] = int(os.stat(path + "-wal").st_size) if os.path.exists(path + "-wal") else 0
        conn = sqlite3.connect(path, timeout=10)
        try:
            result["integrity"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
            result["foreign_keys"] = conn.execute("PRAGMA foreign_key_check").fetchall()[:5]
            result["table_count"] = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        result["integrity"] = f"error: {exc}"
    return result


def _recent_audit(limit: int = 25) -> list[dict[str, Any]]:
    conn = get_db()
    try:
        return [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, timestamp, user_id, action, target_type, target_id, ip_address, metadata_json
                  FROM audit_logs
                 ORDER BY id DESC
                 LIMIT ?
                """,
                (limit,),
            ).fetchall()
        ]
    finally:
        conn.close()


def _crontab_entries() -> dict[str, Any]:
    repo_jobs: list[dict[str, Any]] = []
    if CRONTAB_FILE.exists():
        try:
            for job in parse_crontab(str(CRONTAB_FILE)):
                repo_jobs.append(
                    {
                        "name": job.name,
                        "schedule": job.schedule,
                        "cadence": job.cadence,
                        "command": job.command,
                        "log_path": job.log_path,
                    }
                )
        except Exception as exc:  # noqa: BLE001 — display-only parser
            repo_jobs = [{"name": "parse_error", "schedule": "", "cadence": "", "command": str(exc), "log_path": ""}]

    system_jobs: list[dict[str, Any]] = []
    try:
        proc = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            system_jobs = [
                {"name": f"line-{index}", "schedule": "", "cadence": "system crontab", "command": line, "log_path": ""}
                for index, line in enumerate(proc.stdout.splitlines(), start=1)
                if line.strip() and not line.strip().startswith("#")
            ]
        else:
            system_jobs = [{"name": "none", "schedule": "", "cadence": "unavailable", "command": (proc.stderr or "no crontab").strip(), "log_path": ""}]
    except (OSError, subprocess.SubprocessError) as exc:
        system_jobs = [{"name": "error", "schedule": "", "cadence": "unavailable", "command": str(exc), "log_path": ""}]

    return {"repo": repo_jobs, "system": system_jobs}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@admin_bp.route("/system/health")
@login_required
def admin_system_health():
    _require_admin()
    source_key = request.args.get("log") or "gunicorn"
    if source_key not in LOG_SOURCES:
        source_key = "gunicorn"
    source = LOG_SOURCES[source_key]
    level = (request.args.get("level") or "ALL").upper()
    if level not in {"ALL", *LEVELS}:
        level = "ALL"
    query = (request.args.get("q") or "").strip()[:100]
    try:
        limit = max(20, min(1000, int(request.args.get("lines") or 200)))
    except ValueError:
        limit = 200

    lines = _tail_lines(source["path"], limit=max(512_000, limit * 80))
    visible, total_returned = _filtered_logs(lines, level, query)

    db_health = _db_health()
    backups = _backup_files()
    total_backup_bytes = sum(item["size"] for item in backups)
    disk = shutil.disk_usage(str(PROJECT_ROOT))
    try:
        crontab = _crontab_entries()
    except Exception:  # noqa: BLE001 — display-only
        crontab = {"repo": [], "system": []}

    return render_template(
        "admin_health.html",
        source=source,
        source_key=source_key,
        sources=LOG_SOURCES,
        level=level,
        levels=LEVELS,
        query=query,
        lines=visible,
        total_returned=total_returned,
        limit=limit,
        db=db_health,
        backups=backups,
        backup_count=len(backups),
        backup_bytes=total_backup_bytes,
        disk=disk,
        crontab=crontab,
        audit=_recent_audit(20),
        now=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


@admin_bp.route("/system/health/backup", methods=["POST"])
@login_required
def admin_system_health_backup():
    _require_admin()
    if request.form.get("confirm") != "yes":
        flash("Backup confirmation required.", "error")
        return redirect(url_for("admin.admin_system_health") + "#backups")
    try:
        created = _create_backup()
        conn = get_db()
        try:
            _log_admin_action(
                "system.backup_created",
                target_type="database",
                target_id=created["name"],
                metadata={"size": created["size"], "integrity": created["integrity"]},
                conn=conn,
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — surface the operational failure
        flash(f"Backup failed: {exc}", "error")
        return redirect(url_for("admin.admin_system_health") + "#backups")
    flash(f"Backup created: {created['name']} ({created['size']:,} bytes, integrity ok).", "success")
    return redirect(url_for("admin.admin_system_health") + "#backups")


@admin_bp.route("/system/health/backups/<path:filename>")
@login_required
def admin_system_health_backup_download(filename: str):
    _require_admin()
    # Allowlist: only regular files inside the backup dir or the legacy root
    # pattern, and never a path traversal.
    candidate = (BACKUP_DIR / filename).resolve()
    allowed_roots = [BACKUP_DIR.resolve(), PROJECT_ROOT.resolve()]
    if not any(candidate.is_relative_to(root) for root in allowed_roots):
        abort(404)
    if not candidate.is_file():
        abort(404)
    if not (candidate.name.startswith("blotter-") or re.match(r"^blotter\.db\.backup\.\d{8}_\d{6}$", candidate.name)):
        abort(404)
    return send_file(candidate, as_attachment=True, download_name=candidate.name)


@admin_bp.route("/api/health/logs")
@login_required
def admin_api_health_logs():
    _require_admin()
    source_key = request.args.get("log") or "gunicorn"
    if source_key not in LOG_SOURCES:
        abort(404)
    level = (request.args.get("level") or "ALL").upper()
    if level not in {"ALL", *LEVELS}:
        level = "ALL"
    query = (request.args.get("q") or "").strip()[:100]
    try:
        limit = max(20, min(1000, int(request.args.get("lines") or 200)))
    except ValueError:
        limit = 200
    lines = _tail_lines(LOG_SOURCES[source_key]["path"], limit=max(512_000, limit * 80))
    visible, total = _filtered_logs(lines, level, query)
    return {
        "source": source_key,
        "level": level,
        "query": query,
        "lines": visible,
        "returned": len(visible),
        "total_lines_scanned": total,
    }
