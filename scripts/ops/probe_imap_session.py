"""Probe the IMAP session state bug that kills the 15-minute queue scan.

Symptom: email_worker (queue mode) logs
    command: UID => IMAP session state is inconsistent, please relogin
while email_image_blotter logs in and searches the same account fine.

This probe reproduces the exact sequence email_worker.py runs
(_connect_imap -> select INBOX -> ensure_folders -> UID SEARCH -> UID FETCH)
and prints the server response after each step, so the step that breaks the
session is identified instead of guessed.

    venv/bin/python3 scripts/ops/probe_imap_session.py [--limit 3]

Read-only apart from idempotent CREATE calls, which ensure_folders() already
issues on every run.
"""

from __future__ import annotations

import argparse
import contextlib
import imaplib
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

APP_ROOT = os.path.dirname(os.path.abspath(__file__))
while not os.path.isfile(os.path.join(APP_ROOT, "config.py")):
    _parent = os.path.dirname(APP_ROOT)
    if _parent == APP_ROOT:
        break
    APP_ROOT = _parent
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


def show(label: str, result) -> None:
    typ, data = result
    sample = ""
    if isinstance(data, list) and data:
        first = data[0]
        sample = first.decode("utf-8", "replace")[:120] if isinstance(first, bytes) else str(first)[:120]
    print(f"  {label:<38} -> {typ!s:<6} {sample}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=3, help="how many UIDs to FETCH")
    parser.add_argument("--skip-create", action="store_true", help="omit the ensure_folders step")
    args = parser.parse_args()

    load_env(Path(APP_ROOT) / ".env")
    host = os.getenv("MB_IMAP_SERVER", "")
    port = int(os.getenv("MB_IMAP_PORT", "993") or 993)
    user = os.getenv("MB_EMAIL_USER", "")
    password = os.getenv("MB_EMAIL_PASSWORD", "")

    print(f"account: {user} @ {host}:{port}")
    print(f"password set={bool(password)} len={len(password)} placeholder={bool(password) and set(password) <= {'*'}}")
    if not (host and user and password):
        print("MISSING CONFIG — check MB_IMAP_SERVER / MB_EMAIL_USER / MB_EMAIL_PASSWORD in .env")
        return 2

    imaplib.Commands.setdefault("ID", ("NONAUTH", "AUTH", "SELECTED"))
    mail = imaplib.IMAP4_SSL(host, port)
    mail.socket().settimeout(60)
    try:
        show("LOGIN", mail.login(user, password))
        show("select INBOX", mail.select("INBOX"))
        status, data = mail.uid("SEARCH", None, '(SINCE "%s")' % (datetime.now() - timedelta(days=14)).strftime("%d-%b-%Y"))
        show("UID SEARCH (before folders)", (status, data))
        ids = data[0].split() if status == "OK" and data and data[0] else []
        print(f"  {'matching messages':<38} -> {len(ids)}")

        if not args.skip_create:
            import core.mail_routing as mail_routing

            for kind, name in mail_routing.folder_names().items():
                target = mail_routing.imap_name(name)
                try:
                    show(f"CREATE {target}", mail.create(target))
                except Exception as exc:  # noqa: BLE001
                    print(f"  CREATE {target:<31} -> EXC {type(exc).__name__}: {exc}")

        show("select INBOX (after folders)", mail.select("INBOX"))
        status, data = mail.uid("SEARCH", None, '(SINCE "%s")' % (datetime.now() - timedelta(days=14)).strftime("%d-%b-%Y"))
        show("UID SEARCH (after folders)", (status, data))
        if status == "OK" and data and data[0]:
            ids = data[0].split()[-args.limit:]
        for uid in ids[-args.limit:] if ids else []:
            with contextlib.suppress(Exception):
                show(f"UID FETCH {uid!r}", mail.uid("FETCH", uid, "(RFC822.SIZE)"))

        try:
            status, data = mail.uid("SEARCH", None, "ALL")
            show("UID SEARCH ALL (final)", (status, data))
        except Exception as exc:  # noqa: BLE001
            print(f"  {'UID SEARCH ALL (final)':<38} -> EXC {type(exc).__name__}: {exc}")
    finally:
        with contextlib.suppress(Exception):
            mail.logout()
    print("\nIf UID commands fail only AFTER the CREATE block, ensure_folders is the trigger.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
