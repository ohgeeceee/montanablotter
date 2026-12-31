#!/usr/bin/env python3
"""fleet-panel CLI: bootstrap, nodes, users, watchdog, doctor."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import db  # noqa: E402


def default_config() -> dict:
    return {
        "scope": "system",
        "file_roots": ["/opt/montanablotter/fleet-panel", "/opt/montanablotter/logs", "/opt/montanablotter/services", "/opt/montanablotter/agent-queue"],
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


def install_command(hub_url: str, node_id: str, token: str, role: str, tags: str) -> str:
    return (
        f"curl -fsSL {hub_url}/static/install-collector.sh -o /tmp/fleet-install-collector.sh && "
        f"bash /tmp/fleet-install-collector.sh --hub-url {hub_url} --node-id {node_id} --token {token} "
        f"--role {role} --tags \"{tags}\""
    )


def cmd_init(args: argparse.Namespace) -> int:
    import app as hub

    hub.ensure_bootstrapped()
    print(f"fleet database: {db.DB_PATH}")
    print("admin password file: " + str(BASE / ".admin_password") + " (mode 600; rotate with fleetctl or the UI/CLI)")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import app as hub

    hub.ensure_bootstrapped()
    print(f"fleet-panel {hub.APP_VERSION} on http://{args.host}:{args.port}", flush=True)
    hub.app.run(host=args.host, port=args.port, threaded=True, debug=False)
    return 0


def cmd_node_add(args: argparse.Namespace) -> int:
    node_id = args.id.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", node_id):
        print("invalid node id", file=sys.stderr)
        return 2
    config = default_config()
    if args.config:
        config.update(json.loads(args.config))
    token = secrets.token_urlsafe(32)
    ts = db.now()
    db.init_db()
    conn = db.connect()
    try:
        if conn.execute("SELECT 1 FROM nodes WHERE id=?", (node_id,)).fetchone():
            print(f"node already exists: {node_id}", file=sys.stderr)
            return 1
        conn.execute(
            "INSERT INTO nodes(id,label,role,tags,status,config,token_hash,token_created_at,created_at,updated_at) "
            "VALUES(?,?,?,'pending',?,?,?,?,?,?)",
            (node_id, args.label or node_id, args.role, args.tags, json.dumps(config), db.hash_token(token), ts, ts, ts),
        )
        conn.commit()
    finally:
        conn.close()
    print(f"node {node_id} created (pending onboarding)")
    print(install_command(args.hub_url.rstrip("/"), node_id, token, args.role, args.tags))
    return 0


def cmd_node_token(args: argparse.Namespace) -> int:
    token = secrets.token_urlsafe(32)
    ts = db.now()
    db.init_db()
    conn = db.connect()
    try:
        row = conn.execute("SELECT id,label,role,tags FROM nodes WHERE id=?", (args.id,)).fetchone()
        if row is None:
            print(f"node not found: {args.id}", file=sys.stderr)
            return 1
        conn.execute("UPDATE nodes SET token_hash=?,token_created_at=?,updated_at=? WHERE id=?", (db.hash_token(token), ts, ts, args.id))
        conn.commit()
    finally:
        conn.close()
    print(install_command(args.hub_url.rstrip("/"), args.id, token, row["role"], row["tags"]))
    return 0


def cmd_user_add(args: argparse.Namespace) -> int:
    from werkzeug.security import generate_password_hash

    username = args.username.strip()
    if not username:
        print("username required", file=sys.stderr)
        return 2
    password = args.password or getpass.getpass("Password: ")
    if len(password) < 12:
        print("password must be at least 12 characters", file=sys.stderr)
        return 2
    db.init_db()
    conn = db.connect()
    try:
        if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            print(f"user exists: {username}", file=sys.stderr)
            return 1
        if args.role not in {"admin", "viewer"}:
            print("role must be admin or viewer", file=sys.stderr)
            return 2
        conn.execute(
            "INSERT INTO users(username,role,password_hash,is_active,created_at) VALUES(?,?,?,1,?)",
            (username, args.role, generate_password_hash(password), db.now()),
        )
        conn.commit()
    finally:
        conn.close()
    print(f"user {username} ({args.role}) created")
    return 0


def cmd_watchdog(args: argparse.Namespace) -> int:
    script = BASE / "pipeline" / "fleet_watchdog.py"
    cmd = [sys.executable, str(script)] + args.remaining
    print("running:", " ".join(cmd), flush=True)
    return subprocess.call(cmd)


def cmd_doctor(args: argparse.Namespace) -> int:
    print(f"fleet-panel: {BASE}")
    print(f"fleet db: {db.DB_PATH} exists={db.DB_PATH.exists()}")
    print(f"blotter db: {args.blotter_db} exists={Path(args.blotter_db).exists()}")
    print(f"hermes jobs: /home/ubuntu/.hermes/cron/jobs.json exists={Path('/home/ubuntu/.hermes/cron/jobs.json').exists()}")
    print(f"collector: {BASE / 'collector.py'} exists={(BASE / 'collector.py').exists()}")
    print(f"watchdog: {BASE / 'pipeline' / 'fleet_watchdog.py'} exists={(BASE / 'pipeline' / 'fleet_watchdog.py').exists()}")
    print(f"env: {BASE / '.env'} exists={(BASE / '.env').exists()}")
    if db.DB_PATH.exists():
        conn = db.connect()
        try:
            print("nodes:", conn.execute("SELECT COUNT(*) c FROM nodes").fetchone()["c"])
            print("users:", conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"])
            print("queued tasks:", conn.execute("SELECT COUNT(*) c FROM tasks WHERE status='queued'").fetchone()["c"])
        finally:
            conn.close()
    print(f"tailscale: {shutil.which('tailscale') or 'not found'}")
    print(f"python: {sys.version.split()[0]}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="fleet-panel control utilities")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="initialise DB and bootstrap admin")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("serve", help="run the hub")
    p.add_argument("--host", default=os.environ.get("FLEET_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("FLEET_PORT", "8765")))
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("node-add", help="create a pending node and print the install command")
    p.add_argument("--id", required=True)
    p.add_argument("--label", default="")
    p.add_argument("--role", default="agent", choices=["prod", "dev", "agent", "scraper"])
    p.add_argument("--tags", default="")
    p.add_argument("--config", help="JSON config override")
    p.add_argument("--hub-url", default="http://100.92.199.41:8765")
    p.set_defaults(func=cmd_node_add)

    p = sub.add_parser("node-token", help="rotate a node token and print the install command")
    p.add_argument("--id", required=True)
    p.add_argument("--hub-url", default="http://100.92.199.41:8765")
    p.set_defaults(func=cmd_node_token)

    p = sub.add_parser("user-add", help="add an admin/viewer user")
    p.add_argument("--username", required=True)
    p.add_argument("--role", default="viewer", choices=["admin", "viewer"])
    p.add_argument("--password", help="omit to prompt securely")
    p.set_defaults(func=cmd_user_add)

    p = sub.add_parser("watchdog", help="run the fleet watchdog")
    p.add_argument("remaining", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_watchdog)

    p = sub.add_parser("doctor", help="print environment/path checks")
    p.add_argument("--blotter-db", default="/opt/montanablotter/blotter.db")
    p.set_defaults(func=cmd_doctor)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())