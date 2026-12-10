#!/usr/bin/env python3
"""Reset a Montana Blotter admin password from the shell.

Exists because the admin panel is the only way to change mail credentials, and
a forgotten password therefore blocks every other fix. The password is read
from a no-echo prompt (never argv, never the environment, never the shell
history) and written as a bcrypt hash — the same format admin_login checks.

    ./venv/bin/python scripts/ops/reset_admin_password.py --list
    ./venv/bin/python scripts/ops/reset_admin_password.py --username admin

Also clears recent failed attempts for the account: the login throttle in
app.py counts failures by username OR client IP, and behind nginx every
request looks like 127.0.0.1, so five bad guesses lock the whole panel for
15 minutes. Clearing them lets you log in immediately after the reset.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys

DEFAULT_DB = "/opt/montanablotter/blotter.db"
ADMIN_ROLES = {"super_admin", "admin", "owner", "operator"}
MIN_LENGTH = 8
LOCKOUT_WINDOW_MINUTES = 15


def _db_path(explicit: str | None) -> str:
    return explicit or os.environ.get("MB_DB_PATH") or DEFAULT_DB


def _list_accounts(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT id, username, email, role, is_active, last_login_at FROM users ORDER BY id"
    ).fetchall()
    if not rows:
        print("No users in this database.")
        return 0
    print(f"{'id':>3}  {'username':<20} {'role':<12} {'active':<6} {'last_login':<20} email")
    for rid, username, email, role, active, last in rows:
        flag = "yes" if active else "NO"
        print(f"{rid:>3}  {username:<20} {str(role):<12} {flag:<6} {str(last or '-'):<20} {email or '-'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Reset an admin password (bcrypt, no-echo prompt).")
    ap.add_argument("--username", help="account to reset")
    ap.add_argument("--db", help="path to blotter.db (default: MB_DB_PATH or %s)" % DEFAULT_DB)
    ap.add_argument("--list", action="store_true", help="list accounts and exit")
    args = ap.parse_args()

    path = _db_path(args.db)
    if not os.path.isfile(path):
        print(f"Database not found: {path}")
        return 2

    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row

    if args.list or not args.username:
        rc = _list_accounts(conn)
        if not args.username:
            print("\nPass --username <name> to reset a password.")
        return rc

    row = conn.execute(
        "SELECT id, username, role, is_active FROM users WHERE username = ?", (args.username,)
    ).fetchone()
    if row is None:
        print(f"No such user: {args.username!r}. Use --list to see accounts.")
        return 1

    if (row["role"] or "").strip() not in ADMIN_ROLES:
        print(
            f"WARNING: {row['username']!r} has role {row['role']!r}, which the admin panel "
            f"rejects. Reset it anyway? [y/N] ",
            end="",
            flush=True,
        )
        if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
            print("Aborted.")
            return 1

    first = getpass.getpass(f"New password for {row['username']}: ")
    if len(first) < MIN_LENGTH:
        print(f"Password must be at least {MIN_LENGTH} characters. Nothing changed.")
        return 1
    if first != getpass.getpass("Repeat the new password: "):
        print("Passwords did not match. Nothing changed.")
        return 1

    try:
        import bcrypt
    except ImportError:
        print("bcrypt is not available in this interpreter; run with ./venv/bin/python.")
        return 2

    digest = bcrypt.hashpw(first.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")

    with conn:
        conn.execute("UPDATE users SET password = ? WHERE id = ?", (digest, row["id"]))
        cleared = conn.execute(
            "DELETE FROM auth_login_attempts "
            "WHERE success = 0 AND created_at >= datetime('now', ?)",
            (f"-{LOCKOUT_WINDOW_MINUTES} minutes",),
        ).rowcount

    print(f"\nPassword for {row['username']!r} updated (bcrypt).")
    print(f"Cleared {cleared} recent failed login attempt(s) so the throttle is lifted.")
    if not row["is_active"]:
        print("NOTE: this account is marked inactive — admin login will still refuse it.")
    print("Log in at https://mtblotter.com/admin/login — no restart needed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
