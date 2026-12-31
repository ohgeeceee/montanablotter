#!/usr/bin/env python3
"""fleet watchdog: read-only checks with state-change Discord alerts.

Checks production DB integrity, disk, HTTPS, systemd/user services, Hermes
cron/agent state, support tickets, and source-health anomalies.  It posts to
Discord only when the active-issue fingerprint changes.  Designed to run under
flock (the Hermes cron job does this) and to be dry-runnable.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import db  # noqa: E402

DEFAULT_FLEET_DB = BASE / "fleet.db"
DEFAULT_BLOTTER_DB = Path("/opt/montanablotter/blotter.db")
HERMES_JOBS = Path("/home/ubuntu/.hermes/cron/jobs.json")
VENV_PYTHON = Path("/opt/montanablotter/venv/bin/python3")
SYSTEMD_UNITS = [
    "mtblotter.service",
    "snitchdirectory.service",
    "snitchdirectory-bot.service",
    "tailscaled.service",
    "nginx.service",
    "redis-server.service",
]
USER_UNITS = ["hermes-gateway.service"]


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def run(args: list[str], timeout: int = 20, env: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env, check=False)
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
    except Exception as exc:
        return {"ok": False, "returncode": -1, "stdout": "", "stderr": str(exc)}


def issue(key: str, level: str, title: str, body: str = "") -> dict[str, str]:
    return {"key": key, "level": level, "title": title, "body": body}


def check_db(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return [issue("db.missing", "critical", "blotter database missing", str(path))]
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            result = conn.execute("PRAGMA quick_check").fetchone()
            value = result[0] if result else ""
        finally:
            conn.close()
        if value != "ok":
            return [issue("db.integrity", "critical", "blotter database integrity check failed", str(value))]
        return []
    except Exception as exc:
        return [issue("db.query", "critical", "blotter database query failed", str(exc))]


def check_disk(thresholds: tuple[float, float] = (85.0, 95.0)) -> list[dict[str, str]]:
    out = []
    for mount in ["/", "/opt", "/tmp"]:
        try:
            usage = shutil.disk_usage(mount)
            percent = 100.0 * (usage.used - usage.free) / usage.total if usage.total else 0
        except OSError as exc:
            out.append(issue(f"disk.{mount}", "warning", f"cannot read disk usage for {mount}", str(exc)))
            continue
        level = "critical" if percent >= thresholds[1] else "warning" if percent >= thresholds[0] else "info"
        if level != "info":
            out.append(issue(f"disk.{mount}", level, f"disk {mount} at {percent:.1f}%", f"used={usage.used} free={usage.free} total={usage.total}"))
    return out


def check_https() -> list[dict[str, str]]:
    out = []
    targets = ["https://mtblotter.com/", "https://www.mtblotter.com/"]
    for target in targets:
        try:
            req = urllib.request.Request(target, headers={"User-Agent": "fleet-watchdog/1.0"})
            with urllib.request.urlopen(req, timeout=10) as response:
                code = response.status
            if code >= 400:
                out.append(issue("https." + target, "critical", f"HTTPS check failed for {target}", f"HTTP {code}"))
        except Exception as exc:
            out.append(issue("https." + target, "critical", f"HTTPS check failed for {target}", str(exc)))
    # Certificate expiry for the primary hostname.
    try:
        context = ssl.create_default_context()
        with socket.create_connection(("www.mtblotter.com", 443), timeout=10) as sock:
            with context.wrap_socket(sock, server_hostname="www.mtblotter.com") as tls:
                cert = tls.getpeercert()
        expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc)
        days = (expires - datetime.now(timezone.utc)).days
        if days < 14:
            out.append(issue("tls.expiry", "warning" if days >= 7 else "critical", f"TLS certificate expires in {days} days", expires.isoformat()))
    except Exception as exc:
        out.append(issue("tls.check", "warning", "TLS certificate check unavailable", str(exc)))
    return out


def check_services() -> list[dict[str, str]]:
    out = []
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/1000")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    for unit in SYSTEMD_UNITS:
        result = run(["systemctl", "is-active", unit], timeout=10)
        state = result["stdout"].strip() or "unknown"
        if state in {"active", "activating", "reloading"}:
            continue
        if state == "failed":
            out.append(issue(f"service.{unit}", "critical", f"systemd unit failed: {unit}", state))
        else:
            out.append(issue(f"service.{unit}", "warning", f"systemd unit not active: {unit}", state))
    for unit in USER_UNITS:
        result = run(["systemctl", "--user", "is-active", unit], timeout=10, env=env)
        state = result["stdout"].strip() or "unknown"
        if state == "active":
            continue
        # Fall back to the gateway port if the user bus is unavailable.
        if unit == "hermes-gateway.service":
            port = run(["bash", "-lc", "timeout 2 bash -c '</dev/tcp/127.0.0.1/49385' >/dev/null 2>&1 && echo up || echo down"], timeout=5)
            if port["ok"] and port["stdout"].strip() == "up":
                continue
        out.append(issue(f"user-service.{unit}", "critical" if unit == "hermes-gateway.service" else "warning", f"user unit not active: {unit}", state))
    if shutil.which("pm2"):
        result = run(["pm2", "list"], timeout=15)
        if not result["ok"]:
            out.append(issue("pm2.list", "warning", "pm2 list failed", result["stderr"][:1000]))
    return out


def check_agents(blotter_db: Path) -> list[dict[str, str]]:
    out = []
    if not blotter_db.exists():
        return [issue("agents.db", "warning", "blotter database not found for agent checks", str(blotter_db))]
    try:
        conn = sqlite3.connect(f"file:{blotter_db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            for row in conn.execute("SELECT agent_id,state,current_task,last_heartbeat_at,updated_at FROM agent_runtime_state"):
                last = parse_iso(row["last_heartbeat_at"])
                age = (datetime.now(timezone.utc) - last).total_seconds() if last else None
                if row["state"] in {"blocked", "offline"} or (age is not None and age > 600):
                    out.append(issue(f"agent.{row['agent_id']}", "critical" if row["state"] == "blocked" else "warning", f"agent needs attention: {row['agent_id']}", f"state={row['state']} age={age}s task={row['current_task'] or ''}"))
            for row in conn.execute(
                "SELECT job_name,status,exit_code,finished_at FROM scheduled_job_runs ORDER BY id DESC LIMIT 200"
            ):
                if str(row["status"]).lower() in {"failed", "error", "denied"} and row["finished_at"]:
                    finished = parse_iso(row["finished_at"])
                    if finished and (datetime.now(timezone.utc) - finished).total_seconds() < 7200:
                        out.append(issue(f"job.{row['job_name']}", "warning", f"job failed: {row['job_name']}", f"status={row['status']} exit={row['exit_code']} at={row['finished_at']}"))
        finally:
            conn.close()
    except Exception as exc:
        out.append(issue("agents.query", "warning", "agent state query failed", str(exc)))
    # Hermes cron jobs: enabled jobs with recent errors.
    try:
        raw = json.loads(HERMES_JOBS.read_text(encoding="utf-8"))
        jobs = raw.get("jobs", raw) if isinstance(raw, dict) else raw
        if isinstance(jobs, list):
            for job in jobs:
                if not isinstance(job, dict) or job.get("paused"):
                    continue
                status = str(job.get("last_status") or job.get("state") or "").lower()
                error = str(job.get("last_error") or "")
                if status in {"error", "failed"} or (error and "402" in error):
                    out.append(issue(f"hermes.{job.get('id') or job.get('name')}", "warning", f"Hermes job needs attention: {job.get('name') or job.get('id')}", error[:1000]))
    except Exception:
        pass
    return out


def check_support(blotter_db: Path) -> list[dict[str, str]]:
    if not blotter_db.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{blotter_db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT id,status,created_at,discord_notified_at FROM support_tickets WHERE status='pending_review'").fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    now_dt = datetime.now(timezone.utc)
    missing_discord = 0
    stale = 0
    for row in rows:
        if not row["discord_notified_at"]:
            missing_discord += 1
        created = parse_iso(row["created_at"])
        if created and (now_dt - created).total_seconds() > 3600:
            stale += 1
    out = []
    if missing_discord:
        out.append(issue("support.discord", "warning", f"{missing_discord} pending support ticket(s) not notified to Discord", "review support_tickets where status='pending_review' and discord_notified_at IS NULL"))
    if stale:
        out.append(issue("support.stale", "warning", f"{stale} pending support ticket(s) older than 60 minutes", "the queue may need human review"))
    return out


def check_source_health(blotter_db: Path) -> list[dict[str, str]]:
    """Use the existing source_health dashboard; failures/incomplete rows are issues."""
    if not VENV_PYTHON.exists() or not blotter_db.exists():
        return []
    code = (
        "import json,sqlite3,sys\n"
        f"sys.path.insert(0,'/opt/montanablotter')\n"
        f"conn=sqlite3.connect('file:{blotter_db}?mode=ro',uri=True)\n"
        "from services.ops import source_health\n"
        "print(json.dumps(source_health.build_dashboard(conn)))\n"
    )
    result = run([str(VENV_PYTHON), "-c", code], timeout=90)
    if not result["ok"]:
        return [issue("source.health", "warning", "source health check unavailable", result["stderr"][-1000:])]
    try:
        dashboard = json.loads(result["stdout"])
    except Exception:
        return [issue("source.health", "warning", "source health output was not JSON", result["stdout"][-500:])]
    out = []
    for entry in dashboard.get("entries") or []:
        status = str(entry.get("status") or "").lower()
        if status in {"failing", "incomplete"}:
            label = entry.get("name") or entry.get("county") or entry.get("family") or entry.get("id") or "source"
            out.append(issue(f"source.{label}", "critical" if status == "failing" else "warning", f"source {status}: {label}", str(entry.get("last_error") or "")[:1000]))
    return out


def collect_issues(args: argparse.Namespace) -> list[dict[str, str]]:
    if args.fixture:
        fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
        issues = fixture.get("issues") if isinstance(fixture, dict) else fixture
        return [issue(i.get("key", "fixture"), i.get("level", "warning"), i.get("title", "fixture issue"), i.get("body", "")) for i in issues if isinstance(i, dict)]
    issues: list[dict[str, str]] = []
    issues += check_db(args.blotter_db)
    issues += check_disk()
    issues += check_https()
    issues += check_services()
    issues += check_agents(args.blotter_db)
    issues += check_support(args.blotter_db)
    if args.include_sources:
        issues += check_source_health(args.blotter_db)
    # de-dupe by key, keeping the first
    seen: set[str] = set()
    unique = []
    for item in issues:
        if item["key"] in seen:
            continue
        seen.add(item["key"])
        unique.append(item)
    return unique


def fingerprint(issues: list[dict[str, str]]) -> str:
    if not issues:
        return "ok"
    return "|".join(sorted(f"{i['key']}:{i['level']}" for i in issues))


def build_message(issues: list[dict[str, str]], old_fingerprint: str) -> str:
    new_fp = fingerprint(issues)
    if not issues:
        return "fleet-watchdog: OK — no active issues."
    lines = [f"fleet-watchdog: {len(issues)} active issue(s)"]
    for item in issues[:25]:
        lines.append(f"- [{item['level'].upper()}] {item['title']}" + (f" — {item['body']}" if item["body"] else ""))
    if len(issues) > 25:
        lines.append(f"… and {len(issues) - 25} more")
    if old_fingerprint and old_fingerprint != "ok" and new_fp != "ok":
        lines.append("(issue set changed; previous fingerprint was different)")
    if old_fingerprint and old_fingerprint != "ok" and new_fp == "ok":
        lines.append("Previously active issues have cleared.")
    return "\n".join(lines)


def post_discord(webhook: str, content: str) -> tuple[bool, str]:
    payload = json.dumps({"content": content[:1900]}).encode("utf-8")
    req = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return 200 <= response.status < 300, response.read().decode("utf-8", "replace")[:500]
    except Exception as exc:
        return False, str(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", default=str(DEFAULT_FLEET_DB), help="fleet SQLite DB for alert state")
    parser.add_argument("--blotter-db", default=str(DEFAULT_BLOTTER_DB), help="read-only production blotter DB")
    parser.add_argument("--webhook", default=os.environ.get("FLEET_DISCORD_WEBHOOK", ""), help="Discord webhook URL")
    parser.add_argument("--fixture", help="JSON file with issues; skips live checks (for tests/dry runs)")
    parser.add_argument("--include-sources", action="store_true", help="include source-health failures")
    parser.add_argument("--dry-run", action="store_true", help="print the message/action without posting or updating state")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of plain text")
    args = parser.parse_args()

    load_env(BASE / ".env")
    db.DB_PATH = Path(args.state)
    db.init_db()
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM alert_state WHERE key='fleet-watchdog'").fetchone()
        old_fp = row["fingerprint"] if row else ""
        old_sent = row["last_sent_at"] if row else None
    finally:
        conn.close()

    issues = collect_issues(args)
    new_fp = fingerprint(issues)
    message = build_message(issues, old_fp)
    would_post = bool(issues or new_fp != old_fp) and not (args.dry_run and False)
    # In dry-run, show the action without changing state.
    if args.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "fingerprint": new_fp, "issues": issues, "message": message, "would_post": would_post}, indent=2))
        return 0

    posted = False
    post_error = ""
    if new_fp != old_fp and args.webhook:
        ok, detail = post_discord(args.webhook, message)
        posted = ok
        post_error = detail if not ok else ""
    elif new_fp != old_fp and not args.webhook:
        post_error = "no webhook configured (set FLEET_DISCORD_WEBHOOK or --webhook)"

    conn = db.connect()
    try:
        if new_fp != old_fp and posted:
            db.set_meta(conn, "watchdog.fingerprint", new_fp)
            db.set_meta(conn, "watchdog.last_run", now())
            if posted:
                db.set_meta(conn, "watchdog.last_sent_at", now())
                for item in issues[:200]:
                    conn.execute(
                        "INSERT INTO alerts(ts,level,title,body,fingerprint,sent) VALUES(?,?,?,?,?,1)",
                        (now(), item["level"], item["title"], item["body"], new_fp),
                    )
            conn.execute(
                "INSERT INTO alert_state(key,fingerprint,last_sent_at,last_count,updated_at) VALUES('fleet-watchdog',?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET fingerprint=excluded.fingerprint,last_sent_at=COALESCE(excluded.last_sent_at,alert_state.last_sent_at),last_count=excluded.last_count,updated_at=excluded.updated_at",
                (new_fp, now() if posted else old_sent, len(issues), now()),
            )
        if args.json:
            print(json.dumps({"ok": True, "fingerprint": new_fp, "issues": issues, "posted": posted, "post_error": post_error, "message": message}, indent=2))
        else:
            print(f"fleet-watchdog: {len(issues)} issue(s); fingerprint={new_fp}; posted={posted}")
            for item in issues[:20]:
                print(f"  [{item['level']}] {item['title']}" + (f" — {item['body']}" if item["body"] else ""))
            if post_error:
                print(f"post: {post_error}", file=sys.stderr)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())