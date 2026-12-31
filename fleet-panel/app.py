#!/usr/bin/env python3
"""fleet-panel hub: a Tailscale-only control plane for agents and nodes.

Run with the Python environment that has Flask (the montanablotter venv is
known to have Flask/psutil).  The hub never executes arbitrary commands from
the browser: it creates allowlisted tasks that a node collector executes, and
the collector re-validates every path/unit/action against its own allowlist.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import db  # noqa: E402
from flask import Flask, has_request_context, jsonify, request, send_from_directory, session  # noqa: E402
from werkzeug.security import check_password_hash, generate_password_hash  # noqa: E402

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"

APP_VERSION = "1.0.0"


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


load_env(BASE / ".env")

BLOTTER_DB = Path(os.environ.get("MB_DB_PATH", "/opt/montanablotter/blotter.db"))
HERMES_JOBS = Path(os.environ.get("HERMES_JOBS", "/home/ubuntu/.hermes/cron/jobs.json"))
ADMIN_PASSWORD_FILE = Path(os.environ.get("FLEET_ADMIN_PASSWORD_FILE", str(BASE / ".admin_password")))

app = Flask(__name__, static_folder=None)
app.config.update(
    SECRET_KEY=os.environ.get("FLEET_SECRET_KEY") or "",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("FLEET_COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=12 * 60 * 60,
)

if not app.config["SECRET_KEY"]:
    key_file = BASE / ".secret_key"
    if key_file.exists():
        app.config["SECRET_KEY"] = key_file.read_text(encoding="utf-8").strip()
    else:
        app.config["SECRET_KEY"] = secrets.token_hex(64)
        key_file.write_text(app.config["SECRET_KEY"], encoding="utf-8")
        try:
            key_file.chmod(0o600)
        except OSError:
            pass

TASK_TYPES: dict[str, set[str]] = {
    "health": set(),
    "service_status": {"unit"},
    "service_action": {"unit", "action"},
    "log_tail": {"file", "lines", "offset"},
    "file_list": {"path"},
    "file_read": {"path", "limit"},
    "support_summary": set(),
    "content_dryrun": {"hours"},
    "watchdog_dryrun": set(),
}
VALID_ACTIONS = {"start", "stop", "restart"}
UNIT_RE = re.compile(r"^[A-Za-z0-9@._:+-]{1,120}$")


# ---------------------------------------------------------------------------
# database / auth helpers


def now() -> str:
    return db.now()


def audit(conn: sqlite3.Connection, actor: str, action: str, target: str = "", detail: Any = None) -> None:
    detail_text = json.dumps(detail, default=str) if detail is not None else None
    ip = request.remote_addr if has_request_context() else None
    conn.execute(
        "INSERT INTO audit(ts, actor, action, target, detail, ip) VALUES(?,?,?,?,?,?)",
        (now(), actor, action, target, detail_text, ip),
    )
    conn.commit()


def get_db() -> sqlite3.Connection:
    conn = db.connect()
    return conn


def body_json() -> dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def current_user() -> sqlite3.Row | None:
    uid = session.get("user_id")
    if not uid:
        return None
    conn = get_db()
    try:
        return conn.execute("SELECT * FROM users WHERE id=? AND is_active=1", (uid,)).fetchone()
    finally:
        conn.close()


def login_required(view: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if current_user() is None:
            return jsonify({"error": "authentication required"}), 401
        return view(*args, **kwargs)

    return wrapped


def admin_required(view: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        user = current_user()
        if user is None:
            return jsonify({"error": "authentication required"}), 401
        if user["role"] != "admin":
            return jsonify({"error": "admin role required"}), 403
        return view(*args, **kwargs)

    return wrapped


def csrf_ok() -> bool:
    expected = session.get("csrf", "")
    supplied = request.headers.get("X-CSRF-Token", "")
    return bool(expected) and hmac.compare_digest(expected, supplied)


@app.before_request
def security_gate():
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    if request.path == "/api/login":
        return None
    if request.path.startswith("/api/agent/"):
        # Collector routes authenticate with a bearer node token, not a cookie.
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return jsonify({"error": "node token required"}), 401
        return None
    if not csrf_ok():
        return jsonify({"error": "CSRF token missing or invalid"}), 403
    return None


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store" if request.path.startswith("/api/") else "no-cache"
    return resp


def ensure_bootstrapped() -> None:
    db.init_db()
    conn = db.connect()
    try:
        if conn.execute("SELECT COUNT(*) c FROM users WHERE role='admin' AND is_active=1").fetchone()["c"] == 0:
            password = os.environ.get("FLEET_ADMIN_PASSWORD")
            if not password and ADMIN_PASSWORD_FILE.exists():
                password = ADMIN_PASSWORD_FILE.read_text(encoding="utf-8").strip()
            if not password:
                password = secrets.token_urlsafe(12)
                try:
                    ADMIN_PASSWORD_FILE.write_text(password + "\n", encoding="utf-8")
                    ADMIN_PASSWORD_FILE.chmod(0o600)
                except OSError:
                    pass
            conn.execute(
                "INSERT INTO users(username, role, password_hash, is_active, created_at) VALUES(?,?,?,1,?)",
                ("admin", "admin", generate_password_hash(password), now()),
            )
            audit(conn, "system", "user.bootstrap", "admin", {"note": "admin password from env/file/generated"})
        viewer_user = os.environ.get("FLEET_VIEWER_USERNAME", "viewer")
        viewer_pw = os.environ.get("FLEET_VIEWER_PASSWORD")
        if viewer_pw and not conn.execute(
            "SELECT 1 FROM users WHERE username=? AND is_active=1", (viewer_user,)
        ).fetchone():
            conn.execute(
                "INSERT INTO users(username, role, password_hash, is_active, created_at) VALUES(?,?,?,1,?)",
                (viewer_user, "viewer", generate_password_hash(viewer_pw), now()),
            )
            audit(conn, "system", "user.bootstrap", viewer_user, {"role": "viewer"})
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# node / task helpers


def parse_json(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def latest_heartbeat(node_id: str) -> tuple[sqlite3.Row | None, dict[str, Any]]:
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM node_heartbeats WHERE node_id=? ORDER BY id DESC LIMIT 1",
            (node_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None, {}
    return row, parse_json(row["payload"], {})


def node_public(row: sqlite3.Row) -> dict[str, Any]:
    payload = parse_json(row["config"], {})
    heartbeat, data = latest_heartbeat(row["id"])
    last_seen = row["last_seen_at"] or (heartbeat["ts"] if heartbeat else None)
    age_s = None
    if last_seen:
        try:
            dt = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
            age_s = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        except Exception:
            pass
    status = row["status"]
    if row["status"] == "online" and age_s is not None and age_s > 180:
        status = "offline"
    if row["status"] == "pending":
        status = "pending"
    metrics = {
        "cpu": data.get("cpu_percent"),
        "memory_percent": data.get("memory_percent"),
        "disk_percent": data.get("disk_percent"),
        "uptime_s": data.get("uptime_s"),
        "load1": data.get("load1"),
        "hostname": data.get("hostname"),
        "platform": data.get("platform"),
        "timestamp": data.get("ts") or (heartbeat["ts"] if heartbeat else None),
    }
    return {
        "id": row["id"],
        "label": row["label"],
        "role": row["role"],
        "tags": [t for t in (row["tags"] or "").split(",") if t],
        "platform": row["platform"] or data.get("platform"),
        "host": row["host"] or data.get("hostname"),
        "status": status,
        "last_seen_at": last_seen,
        "age_s": age_s,
        "collector_version": row["collector_version"],
        "capabilities": parse_json(row["capabilities"], {}),
        "config": parse_json(row["config"], {}),
        "metrics": metrics,
        "services": data.get("services", []),
        "agents": data.get("agents", []),
        "log_files": [entry.get("file") for entry in data.get("logs", []) if entry.get("file")],
        "has_heartbeat": heartbeat is not None,
        "pending_onboarding": row["status"] == "pending" and not heartbeat,
    }


def create_task(node_id: str, task_type: str, params: dict[str, Any], actor: str, wait: bool = False, timeout: float = 15.0) -> dict[str, Any]:
    if task_type not in TASK_TYPES:
        return {"error": f"unsupported task type: {task_type}"}
    allowed = TASK_TYPES[task_type]
    clean = {k: v for k, v in params.items() if k in allowed}
    if task_type == "service_action":
        if clean.get("action") not in VALID_ACTIONS:
            return {"error": "action must be start, stop, or restart"}
        unit = str(clean.get("unit", ""))
        if not UNIT_RE.fullmatch(unit):
            return {"error": "invalid unit name"}
        conn = get_db()
        try:
            node = conn.execute("SELECT config FROM nodes WHERE id=?", (node_id,)).fetchone()
        finally:
            conn.close()
        if node is None:
            return {"error": "node not found"}
        allowed_units = set(parse_json(node["config"], {}).get("allowed_units", []))
        if allowed_units and unit not in allowed_units:
            return {"error": "unit is not in this node's allowed_units"}
    if task_type == "service_status":
        unit = str(clean.get("unit", ""))
        if not UNIT_RE.fullmatch(unit):
            return {"error": "invalid unit name"}
        conn = get_db()
        try:
            node = conn.execute("SELECT config FROM nodes WHERE id=?", (node_id,)).fetchone()
        finally:
            conn.close()
        if node is not None:
            allowed_units = set(parse_json(node["config"], {}).get("allowed_units", []))
            if allowed_units and unit not in allowed_units:
                return {"error": "unit is not in this node's allowed_units"}
    if task_type == "log_tail":
        try:
            clean["lines"] = max(1, min(int(clean.get("lines", 200)), 1000))
        except Exception:
            return {"error": "lines must be an integer"}
        try:
            clean["offset"] = max(0, int(clean.get("offset", 0)))
        except Exception:
            return {"error": "offset must be an integer"}
    if task_type == "file_read":
        try:
            clean["limit"] = max(1, min(int(clean.get("limit", 40000)), 200000))
        except Exception:
            return {"error": "limit must be an integer"}
    conn = get_db()
    try:
        node = conn.execute("SELECT id,status FROM nodes WHERE id=?", (node_id,)).fetchone()
        if node is None:
            return {"error": "node not found"}
        if node["status"] == "pending":
            return {"error": "node is not onboarded yet"}
        if db.get_meta(conn, "maintenance", "0") == "1" and task_type in {
            "service_action",
        }:
            return {"error": "maintenance/kill switch is on"}
        cur = conn.execute(
            "INSERT INTO tasks(node_id,type,params,created_by,status,created_at) VALUES(?,?,?,?,'queued',?)",
            (node_id, task_type, json.dumps(clean), actor, now()),
        )
        task_id = int(cur.lastrowid)
        audit(conn, actor, "task.create", node_id, {"type": task_type, "params": clean})
        conn.commit()
    finally:
        conn.close()
    if not wait:
        return {"task_id": task_id, "status": "queued"}
    deadline = time.time() + timeout
    while time.time() < deadline:
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return {"error": "task disappeared"}
        if row["status"] in {"succeeded", "failed", "denied"}:
            return {
                "task_id": task_id,
                "status": row["status"],
                "result": parse_json(row["result"], None),
                "error": row["error"],
            }
        time.sleep(0.4)
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    if row is not None and row["status"] == "queued":
        return {"task_id": task_id, "status": "queued", "message": "collector is offline or slow"}
    return {"task_id": task_id, "status": row["status"] if row else "unknown", "result": parse_json(row["result"], None) if row else None, "error": row["error"] if row else None}


def agent_node_from_request() -> sqlite3.Row | None:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    if not token:
        return None
    token_hash = db.hash_token(token)
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM nodes WHERE token_hash=?", (token_hash,)).fetchall()
    finally:
        conn.close()
    for row in rows:
        if request.headers.get("X-Node-Id") in {"", row["id"]}:
            return row
    return None


def require_agent_node() -> sqlite3.Row:
    node = agent_node_from_request()
    if node is None:
        return None  # type: ignore[return-value]
    return node


# ---------------------------------------------------------------------------
# web / dashboard API


@app.get("/")
def index():
    return send_from_directory(STATIC, "index.html")


@app.get("/static/<path:path>")
def static_files(path: str):
    return send_from_directory(STATIC, path)


@app.get("/api/health")
def health():
    conn = get_db()
    try:
        nodes = conn.execute("SELECT COUNT(*) c FROM nodes").fetchone()["c"]
        online = conn.execute("SELECT COUNT(*) c FROM nodes WHERE status='online'").fetchone()["c"]
        tasks = conn.execute("SELECT COUNT(*) c FROM tasks WHERE status='queued'").fetchone()["c"]
    finally:
        conn.close()
    return jsonify({"ok": True, "version": APP_VERSION, "nodes": nodes, "online": online, "queued_tasks": tasks, "time": now()})


@app.post("/api/login")
def login():
    data = body_json()
    username = str(data.get("username", ""))
    password = str(data.get("password", ""))
    # Simple in-memory throttle per process; good enough for a tailnet UI.
    now_ts = time.time()
    bucket = app.extensions.setdefault("login_failures", {})
    attempts = [t for t in bucket.get(username, []) if now_ts - t < 300]
    bucket[username] = attempts
    if len(attempts) >= 8:
        return jsonify({"error": "too many failed attempts; wait"}), 429
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM users WHERE username=? AND is_active=1", (username,)).fetchone()
        ok = bool(row and check_password_hash(row["password_hash"], password))
        if ok:
            session.clear()
            session["user_id"] = row["id"]
            session["csrf"] = secrets.token_hex(32)
            audit(conn, row["username"], "login", "")
            conn.commit()
            return jsonify({"ok": True, "username": row["username"], "role": row["role"], "csrf": session["csrf"]})
        attempts.append(now_ts)
        bucket[username] = attempts
        audit(conn, username or "?", "login.failure", "", {"reason": "bad credentials"})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"error": "invalid credentials"}), 401


@app.post("/api/logout")
@login_required
def logout():
    conn = get_db()
    try:
        audit(conn, current_user()["username"], "logout", "")
        conn.commit()
    finally:
        conn.close()
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/me")
def me():
    user = current_user()
    if user is None:
        return jsonify({"error": "authentication required"}), 401
    return jsonify({"username": user["username"], "role": user["role"], "csrf": session.get("csrf"), "version": APP_VERSION})


@app.get("/api/csrf")
def csrf():
    user = current_user()
    if user is None:
        return jsonify({"error": "authentication required"}), 401
    return jsonify({"csrf": session.get("csrf")})


@app.get("/api/nodes")
@login_required
def list_nodes():
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM nodes ORDER BY created_at").fetchall()
        out = [node_public(row) for row in rows]
    finally:
        conn.close()
    return jsonify({"nodes": out})


@app.post("/api/nodes")
@admin_required
def add_node():
    data = body_json()
    node_id = str(data.get("id", "")).strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", node_id):
        return jsonify({"error": "id must be 2-64 chars: lowercase letters, digits, '-' or '_'"}), 400
    label = str(data.get("label") or node_id)[:120]
    role = str(data.get("role") or "agent")
    if role not in {"prod", "dev", "agent", "scraper"}:
        return jsonify({"error": "role must be prod, dev, agent, or scraper"}), 400
    tags = ",".join(t.strip() for t in str(data.get("tags", "")).split(",") if t.strip())[:240]
    config = dict(DEFAULT_CONFIG)
    config.update(data.get("config") or {})
    config = {k: v for k, v in config.items() if k in DEFAULT_CONFIG or k in {"allowed_units", "log_files", "file_roots"}}
    token = secrets.token_urlsafe(32)
    ts = now()
    conn = get_db()
    try:
        exists = conn.execute("SELECT 1 FROM nodes WHERE id=?", (node_id,)).fetchone()
        if exists:
            return jsonify({"error": "node id already exists"}), 409
        conn.execute(
            "INSERT INTO nodes(id,label,role,tags,status,config,token_hash,token_created_at,created_at,updated_at) "
            "VALUES(?,?,?,'pending',?,?,?,?,?,?)",
            (node_id, label, role, tags, json.dumps(config), db.hash_token(token), ts, ts, ts),
        )
        audit(conn, "admin", "node.create", node_id, {"role": role, "tags": tags})
        conn.commit()
    finally:
        conn.close()
    install = (
        "curl -fsSL {url}/static/install-collector.sh -o /tmp/fleet-install-collector.sh && "
        "bash /tmp/fleet-install-collector.sh --hub-url {url} --node-id {node} --token {tok} "
        "--role {role} --tags \"{tags}\""
    ).format(url=request.host_url.rstrip("/"), node=node_id, tok=token, role=role, tags=tags)
    return jsonify({"ok": True, "node": node_id, "token": token, "install_command": install})


DEFAULT_CONFIG = {
    "scope": "system",
    "file_roots": [
        "/opt/montanablotter/fleet-panel",
        "/opt/montanablotter/logs",
        "/opt/montanablotter/services",
        "/opt/montanablotter/agent-queue",
    ],
    "log_files": ["/opt/montanablotter/logs/*.log"],
    "allowed_units": [
        "mtblotter.service",
        "snitchdirectory.service",
        "snitchdirectory-bot.service",
        "tailscaled.service",
        "nginx.service",
        "redis-server.service",
    ],
    "blotter_db": "/opt/montanablotter/blotter.db",
    "hermes_jobs": "/home/ubuntu/.hermes/cron/jobs.json",
    "privileged_helper": "/usr/local/lib/fleet-panel/ctl.py",
    "poll_seconds": 15,
}


@app.get("/api/nodes/<node_id>")
@login_required
def node_detail(node_id: str):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if row is None:
            return jsonify({"error": "node not found"}), 404
        public = node_public(row)
        heartbeat, data = latest_heartbeat(node_id)
        public["last_task"] = None
        recent = conn.execute(
            "SELECT id,type,status,created_at,finished_at,error FROM tasks WHERE node_id=? ORDER BY id DESC LIMIT 5",
            (node_id,),
        ).fetchall()
        public["recent_tasks"] = [dict(r) for r in recent]
        public["last_heartbeat_at"] = heartbeat["ts"] if heartbeat else None
        public["metrics_history"] = [
            {"ts": r["ts"], "cpu": r["cpu"], "memory_percent": r["memory_percent"], "disk_percent": r["disk_percent"], "uptime_s": r["uptime_s"]}
            for r in conn.execute(
                "SELECT ts,cpu,memory_percent,disk_percent,uptime_s FROM node_heartbeats WHERE node_id=? ORDER BY id DESC LIMIT 60",
                (node_id,),
            )
        ]
    finally:
        conn.close()
    return jsonify(public)


@app.get("/api/nodes/<node_id>/metrics")
@login_required
def node_metrics(node_id: str):
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM nodes WHERE id=?", (node_id,)).fetchone():
            return jsonify({"error": "node not found"}), 404
        rows = conn.execute(
            "SELECT ts,cpu,memory_percent,disk_percent,uptime_s,payload FROM node_heartbeats WHERE node_id=? ORDER BY id DESC LIMIT 500",
            (node_id,),
        ).fetchall()
    finally:
        conn.close()
    return jsonify({"node_id": node_id, "metrics": [
        {"ts": r["ts"], "cpu": r["cpu"], "memory_percent": r["memory_percent"], "disk_percent": r["disk_percent"], "uptime_s": r["uptime_s"]}
        for r in rows
    ]})


@app.get("/api/nodes/<node_id>/services")
@login_required
def node_services(node_id: str):
    _, data = latest_heartbeat(node_id)
    return jsonify({"node_id": node_id, "services": data.get("services", []), "timestamp": data.get("ts")})


@app.get("/api/nodes/<node_id>/logs")
@login_required
def node_logs(node_id: str):
    _, data = latest_heartbeat(node_id)
    logs = data.get("logs", [])
    file_filter = request.args.get("file", "")
    q = request.args.get("q", "")
    level = request.args.get("level", "").lower()
    lines = request.args.get("lines", "", type=int) or 200
    selected = [entry for entry in logs if not file_filter or entry.get("file") == file_filter]
    out = []
    for entry in selected:
        entries = entry.get("lines") or []
        if q:
            needle = q.lower()
            entries = [line for line in entries if needle in line.lower()]
        if level != "all":
            entries = [line for line in entries if level in line.lower()]
        if len(entries) > lines:
            entries = entries[-lines:]
        out.append({"file": entry.get("file"), "lines": entries, "next_offset": entry.get("next_offset")})
    return jsonify({"node_id": node_id, "timestamp": data.get("ts"), "logs": out})


@app.get("/api/nodes/<node_id>/agents")
@login_required
def node_agents(node_id: str):
    _, data = latest_heartbeat(node_id)
    return jsonify({"node_id": node_id, "agents": data.get("agents", []), "timestamp": data.get("ts")})


@app.get("/api/nodes/<node_id>/files")
@login_required
def node_file_list(node_id: str):
    path = request.args.get("path", "/")
    result = create_task(node_id, "file_list", {"path": path}, current_user()["username"], wait=True, timeout=20)
    return jsonify(result)


@app.get("/api/nodes/<node_id>/file")
@login_required
def node_file_read(node_id: str):
    path = request.args.get("path", "")
    limit = request.args.get("limit", 40000, type=int)
    result = create_task(node_id, "file_read", {"path": path, "limit": limit}, current_user()["username"], wait=True, timeout=20)
    return jsonify(result)


@app.get("/api/tasks")
@login_required
def list_tasks():
    node_id = request.args.get("node_id", "")
    status = request.args.get("status", "")
    conn = get_db()
    try:
        sql = "SELECT * FROM tasks WHERE 1=1"
        args: list[Any] = []
        if node_id:
            sql += " AND node_id=?"
            args.append(node_id)
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT 200"
        rows = conn.execute(sql, args).fetchall()
        out = [dict(r) for r in rows]
        for row in out:
            row["result"] = parse_json(row["result"], None)
            row["params"] = parse_json(row["params"], {})
    finally:
        conn.close()
    return jsonify({"tasks": out})


@app.post("/api/tasks")
@admin_required
def post_task():
    data = body_json()
    node_id = str(data.get("node_id", ""))
    task_type = str(data.get("type", ""))
    params = data.get("params") if isinstance(data.get("params"), dict) else {}
    wait = bool(data.get("wait", False))
    result = create_task(node_id, task_type, params, current_user()["username"], wait=wait, timeout=float(data.get("timeout", 20)))
    return jsonify(result), (202 if result.get("status") == "queued" and "task_id" in result else 200)


@app.get("/api/tasks/<int:task_id>")
@login_required
def get_task(task_id: int):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return jsonify({"error": "task not found"}), 404
        out = dict(row)
        out["result"] = parse_json(out["result"], None)
        out["params"] = parse_json(out["params"], {})
    finally:
        conn.close()
    return jsonify(out)


@app.get("/api/agents")
@login_required
def agents():
    agents_map: dict[str, dict[str, Any]] = {}

    def merge(item: dict[str, Any], source: str) -> None:
        key = str(item.get("agent_id") or item.get("id") or item.get("job_name") or "")
        if not key:
            return
        item = dict(item)
        item.setdefault("agent_id", key)
        item["source"] = source
        old = agents_map.get(key)
        if old is None or str(item.get("last_heartbeat_at") or "") >= str(old.get("last_heartbeat_at") or ""):
            agents_map[key] = item

    # mtblotter agent runtime + job history
    agents_map: dict[str, dict[str, Any]] = {}
    support_counts: dict[str, Any] = {"error": "database unavailable"}
    support_latest: list[dict[str, Any]] = []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{BLOTTER_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        for row in conn.execute(
            "SELECT agent_id,display_name,runtime,state,current_task,problem_id,step_label,last_tool,detail_text,last_heartbeat_at,state_started_at,updated_at "
            "FROM agent_runtime_state"
        ):
            merge(
                {
                    "agent_id": row["agent_id"],
                    "display_name": row["display_name"],
                    "runtime": row["runtime"],
                    "state": row["state"],
                    "current_task": row["current_task"],
                    "problem_id": row["problem_id"],
                    "step_label": row["step_label"],
                    "last_tool": row["last_tool"],
                    "detail_text": row["detail_text"],
                    "last_heartbeat_at": row["last_heartbeat_at"],
                    "state_started_at": row["state_started_at"],
                },
                "agent_runtime",
            )
        recent_events = conn.execute(
            "SELECT agent_id,event_type,state,message,tool_name,created_at FROM agent_runtime_events ORDER BY id DESC LIMIT 200"
        ).fetchall()
        for row in recent_events[-100:]:
            merge(
                {
                    "agent_id": row["agent_id"],
                    "event_type": row["event_type"],
                    "state": row["state"],
                    "message": row["message"],
                    "tool_name": row["tool_name"],
                    "created_at": row["created_at"],
                },
                "agent_event",
            )
        job_runs = conn.execute(
            "SELECT job_name,status,exit_code,started_at,finished_at,duration_seconds,output_excerpt,model "
            "FROM scheduled_job_runs ORDER BY id DESC LIMIT 300"
        ).fetchall()
        for row in job_runs[-200:]:
            merge(
                {
                    "agent_id": row["job_name"],
                    "display_name": row["job_name"],
                    "runtime": "scheduled_job",
                    "state": row["status"],
                    "current_task": "",
                    "last_heartbeat_at": row["finished_at"] or row["started_at"],
                    "last_run": {
                        "status": row["status"],
                        "exit_code": row["exit_code"],
                        "finished_at": row["finished_at"],
                        "duration_seconds": row["duration_seconds"],
                        "output_excerpt": (row["output_excerpt"] or "")[:1000],
                        "model": row["model"],
                    },
                },
                "scheduled_job",
            )
        support_counts = {"pending_review": 0, "stale_pending_review": 0, "missing_discord": 0, "total": 0}
        try:
            support_counts["total"] = conn.execute("SELECT COUNT(*) c FROM support_tickets").fetchone()["c"]
            support_counts["pending_review"] = conn.execute(
                "SELECT COUNT(*) c FROM support_tickets WHERE status='pending_review'"
            ).fetchone()["c"]
            support_counts["missing_discord"] = conn.execute(
                "SELECT COUNT(*) c FROM support_tickets WHERE status='pending_review' AND discord_notified_at IS NULL"
            ).fetchone()["c"]
            support_counts["stale_pending_review"] = conn.execute(
                "SELECT COUNT(*) c FROM support_tickets WHERE status='pending_review' AND created_at < datetime('now','-60 minutes')"
            ).fetchone()["c"]
        except Exception:
            pass
        support_latest = []
        try:
            for row in conn.execute(
                "SELECT id,channel,sender_handle,category,status,created_at,discord_notified_at,draft_reply "
                "FROM support_tickets WHERE status='pending_review' ORDER BY created_at DESC LIMIT 20"
            ):
                support_latest.append(dict(row))
        except Exception:
            pass
    except Exception as exc:
        support_counts = {"error": str(exc)}
    finally:
        if conn is not None:
            conn.close()

    # Hermes cron jobs (defensive: jobs.json shape can vary)
    hermes_jobs = []
    try:
        raw = json.loads(HERMES_JOBS.read_text(encoding="utf-8"))
        jobs = raw.get("jobs", raw) if isinstance(raw, dict) else raw
        if isinstance(jobs, list):
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                hermes_jobs.append(
                    {
                        "id": job.get("id") or job.get("name"),
                        "name": job.get("name") or job.get("id"),
                        "schedule": job.get("schedule") or job.get("cron") or "",
                        "enabled": job.get("enabled", job.get("paused", False)) is not False and not job.get("paused", False),
                        "paused": bool(job.get("paused", False)),
                        "last_status": job.get("last_status") or job.get("state") or "",
                        "last_error": job.get("last_error") or "",
                        "next_run": job.get("next_run") or job.get("next_run_at") or "",
                        "model": job.get("model") or "",
                    }
                )
    except Exception:
        pass

    # collector-reported agents for remote nodes
    conn = get_db()
    try:
        nodes = conn.execute("SELECT id FROM nodes WHERE status!='pending'").fetchall()
    finally:
        conn.close()
    for node in nodes:
        _, data = latest_heartbeat(node["id"])
        for item in data.get("agents", []):
            merge(item, f"collector:{node['id']}")

    return jsonify(
        {
            "agents": list(agents_map.values()),
            "hermes_jobs": hermes_jobs,
            "support_counts": support_counts,
            "support_latest": support_latest if conn is not None else [],
            "blotter_db": str(BLOTTER_DB),
            "hermes_jobs_file": str(HERMES_JOBS),
        }
    )


@app.get("/api/alerts")
@login_required
def alerts():
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 200").fetchall()
    finally:
        conn.close()
    return jsonify({"alerts": [dict(r) for r in rows]})


@app.get("/api/audit")
@login_required
def audit_log():
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 200").fetchall()
    finally:
        conn.close()
    return jsonify({"events": [dict(r) for r in rows]})


@app.get("/api/users")
@login_required
def users():
    conn = get_db()
    try:
        rows = conn.execute("SELECT id,username,role,is_active,created_at FROM users ORDER BY id").fetchall()
    finally:
        conn.close()
    return jsonify({"users": [dict(r) for r in rows]})


@app.post("/api/users")
@admin_required
def add_user():
    data = body_json()
    username = str(data.get("username", "")).strip()
    role = str(data.get("role", "viewer"))
    password = str(data.get("password", ""))
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{3,64}", username):
        return jsonify({"error": "invalid username"}), 400
    if role not in {"admin", "viewer"}:
        return jsonify({"error": "role must be admin or viewer"}), 400
    if len(password) < 12:
        return jsonify({"error": "password must be at least 12 characters"}), 400
    conn = get_db()
    try:
        if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            return jsonify({"error": "username exists"}), 409
        conn.execute(
            "INSERT INTO users(username,role,password_hash,is_active,created_at) VALUES(?,?,?,1,?)",
            (username, role, generate_password_hash(password), now()),
        )
        audit(conn, "admin", "user.create", username, {"role": role})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "username": username, "role": role})


@app.get("/api/killswitch")
@login_required
def killswitch_get():
    conn = get_db()
    try:
        value = db.get_meta(conn, "maintenance", "0") == "1"
    finally:
        conn.close()
    return jsonify({"maintenance": value})


@app.post("/api/killswitch")
@admin_required
def killswitch_post():
    data = body_json()
    value = "1" if data.get("on") else "0"
    conn = get_db()
    try:
        db.set_meta(conn, "maintenance", value)
        audit(conn, current_user()["username"], "killswitch", "", {"on": value == "1"})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"maintenance": value == "1"})


# ---------------------------------------------------------------------------
# collector API


@app.post("/api/agent/register")
def agent_register():
    node = require_agent_node()
    if node is None:
        return jsonify({"error": "invalid node token"}), 401
    data = request.get_json(silent=True) or {}
    ts = now()
    new_config = data.get("config") if isinstance(data.get("config"), dict) else None
    conn = get_db()
    try:
        conn.execute(
            "UPDATE nodes SET label=?, platform=?, host=?, status='online', last_seen_at=?, collector_version=?, "
            "capabilities=?, config=COALESCE(?, config), updated_at=? WHERE id=?",
            (
                str(data.get("label") or node["label"])[:120],
                data.get("platform"),
                data.get("hostname"),
                ts,
                data.get("collector_version"),
                json.dumps(data.get("capabilities", {})),
                json.dumps(new_config) if new_config else None,
                ts,
                node["id"],
            ),
        )
        audit(conn, f"node:{node['id']}", "node.register", node["id"], {"version": data.get("collector_version")})
        conn.commit()
        config = new_config or parse_json(node["config"], {})
    finally:
        conn.close()
    return jsonify({"ok": True, "node_id": node["id"], "config": config, "poll_seconds": int(config.get("poll_seconds", 15)), "task_poll_seconds": 2})


@app.post("/api/agent/heartbeat")
def agent_heartbeat():
    node = require_agent_node()
    if node is None:
        return jsonify({"error": "invalid node token"}), 401
    data = request.get_json(silent=True) or {}
    ts = data.get("ts") or now()
    try:
        cpu = float(data.get("cpu_percent")) if data.get("cpu_percent") is not None else None
        mem = float(data.get("memory_percent")) if data.get("memory_percent") is not None else None
        disk = float(data.get("disk_percent")) if data.get("disk_percent") is not None else None
        uptime = int(data["uptime_s"]) if data.get("uptime_s") is not None else None
    except Exception:
        return jsonify({"error": "invalid metrics types"}), 400
    payload = json.dumps(data, default=str)
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO node_heartbeats(node_id,ts,cpu,memory_percent,disk_percent,uptime_s,payload) VALUES(?,?,?,?,?,?,?)",
            (node["id"], ts, cpu, mem, disk, uptime, payload),
        )
        conn.execute(
            "UPDATE nodes SET status='online',last_seen_at=?,collector_version=COALESCE(?,collector_version),capabilities=COALESCE(NULLIF(?, ''),capabilities),updated_at=? WHERE id=?",
            (
                ts,
                data.get("collector_version"),
                json.dumps(data.get("capabilities", {})) if data.get("capabilities") else "",
                ts,
                node["id"],
            ),
        )
        # Keep the history bounded.
        conn.execute(
            "DELETE FROM node_heartbeats WHERE id NOT IN (SELECT id FROM node_heartbeats WHERE node_id=? ORDER BY id DESC LIMIT 1000)",
            (node["id"],),
        )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "now": ts})


@app.get("/api/agent/jobs")
def agent_jobs():
    node = require_agent_node()
    if node is None:
        return jsonify({"error": "invalid node token"}), 401
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE node_id=? AND status='queued' ORDER BY id LIMIT 5",
            (node["id"],),
        ).fetchall()
        if rows:
            ids = [r["id"] for r in rows]
            conn.execute(
                "UPDATE tasks SET status='dispatched',started_at=COALESCE(started_at,?),dispatch_attempts=dispatch_attempts+1 WHERE id IN (%s)"
                % ",".join("?" * len(ids)),
                (now(), *ids),
            )
            conn.commit()
        out = []
        for row in rows:
            out.append(
                {
                    "id": row["id"],
                    "type": row["type"],
                    "params": parse_json(row["params"], {}),
                    "created_at": row["created_at"],
                }
            )
    finally:
        conn.close()
    return jsonify({"tasks": out})


@app.post("/api/agent/job/result")
def agent_job_result():
    node = require_agent_node()
    if node is None:
        return jsonify({"error": "invalid node token"}), 401
    data = request.get_json(silent=True) or {}
    try:
        task_id = int(data.get("id"))
    except Exception:
        return jsonify({"error": "invalid task id"}), 400
    status = str(data.get("status", "failed"))
    if status not in {"succeeded", "failed", "denied"}:
        status = "failed"
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id=? AND node_id=?", (task_id, node["id"])).fetchone()
        if row is None:
            return jsonify({"error": "task not found for node"}), 404
        conn.execute(
            "UPDATE tasks SET status=?,result=?,error=?,finished_at=? WHERE id=?",
            (
                status,
                json.dumps(data.get("result"), default=str) if data.get("result") is not None else None,
                data.get("error"),
                now(),
                task_id,
            ),
        )
        audit(conn, f"node:{node['id']}", "task.result", str(task_id), {"status": status})
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# errors / entry point


@app.errorhandler(404)
def not_found(_exc):
    if request.path.startswith("/api/"):
        return jsonify({"error": "not found"}), 404
    return send_from_directory(STATIC, "index.html")


@app.errorhandler(405)
def method_not_allowed(_exc):
    return jsonify({"error": "method not allowed"}), 405


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="fleet-panel hub")
    parser.add_argument("--host", default=os.environ.get("FLEET_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("FLEET_PORT", "8765")))
    parser.add_argument("--init-only", action="store_true", help="initialise database/users and exit")
    args = parser.parse_args()
    ensure_bootstrapped()
    if args.init_only:
        print(f"fleet-panel initialised: {db.DB_PATH}")
        return
    print(f"fleet-panel {APP_VERSION} on http://{args.host}:{args.port}", flush=True)
    app.run(host=args.host, port=args.port, threaded=True, debug=False)


if __name__ == "__main__":
    main()