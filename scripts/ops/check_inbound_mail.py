#!/usr/bin/env python3
"""Inbound mailbox inspector — read-only.

Answers one question: "what is actually landing in the mailbox the email
worker polls?" Used when an email-fed pipeline (e.g. the Hill County /
Havre daily jail roster DOCX) looks silent.

Prints, for the last N days of INBOX: UID, date, sender, subject, attachment
names/types, and flags messages that look like a jail roster. Also reports
login/folder state so a rejected credential is unambiguous.

Never writes, never moves mail, never prints the password.
"""

from __future__ import annotations

import argparse
import email
import imaplib
import os
import ssl
import sys
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APP_ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(APP_ROOT / ".env")
except Exception:
    pass

ROSTER_HINTS = ("roster", "jail", "inmate", "detention", "hill county", "havre")


def _decode(value) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _accounts() -> list[tuple[str, str, str, int]]:
    """(host, user, password, port) for each configured inbox."""
    out = []
    user = (os.getenv("MB_EMAIL_USER") or "").strip()
    pwd = (os.getenv("MAILBOX_PASSWORD") or os.getenv("MB_EMAIL_PASSWORD") or "").strip()
    host = (os.getenv("MAIL_IMAP_HOST") or os.getenv("MB_IMAP_SERVER") or "imap.dreamhost.com").strip()
    port = int(os.getenv("MB_IMAP_PORT") or 993)
    if user and pwd:
        out.append((host, user, pwd, port))
    g_user = (os.getenv("MB_GMAIL_IMAP_USER") or "").strip()
    g_pwd = (os.getenv("MB_GMAIL_IMAP_PASSWORD") or "").strip()
    if g_user and g_pwd:
        out.append((
            os.getenv("MB_GMAIL_IMAP_SERVER") or "imap.gmail.com",
            g_user, g_pwd, int(os.getenv("MB_GMAIL_IMAP_PORT") or 993),
        ))
    return out


def _attachments(msg) -> list[str]:
    found = []
    for part in msg.walk():
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        if filename or disp == "attachment":
            found.append(_decode(filename) or "(unnamed)")
    return found


def inspect(host: str, user: str, pwd: str, port: int, days: int, limit: int, folder: str) -> int:
    print(f"=== {user} @ {host}:{port} (password length {len(pwd)})")
    try:
        mail = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=25)
    except Exception as exc:
        print(f"  CONNECT FAILED: {type(exc).__name__}: {exc}")
        return 1

    rc = 0
    try:
        try:
            mail.login(user, pwd)
            print("  LOGIN OK")
        except Exception as exc:
            print(f"  LOGIN FAILED: {type(exc).__name__}: {exc}")
            print("  -> the stored mailbox password is rejected; fix it at /admin/system/mail")
            return 1

        status, boxes = mail.list()
        if status == "OK":
            print(f"  folders visible: {len(boxes or [])}")

        status, _ = mail.select(folder, readonly=True)
        if status != "OK":
            print(f"  could not open {folder!r}")
            return 1

        since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
        status, data = mail.uid("SEARCH", None, f'(SINCE "{since}")')
        uids = (data[0] or b"").split() if status == "OK" else []
        print(f"  {len(uids)} message(s) in {folder} since {since}; newest first:")

        roster_hits = 0
        for uid in sorted(uids, key=lambda v: int(v), reverse=True)[:limit]:
            status, payload = mail.uid("FETCH", uid, "(RFC822)")
            if status != "OK" or not payload or not isinstance(payload[0], tuple):
                continue
            msg = email.message_from_bytes(payload[0][1])
            subject = _decode(msg.get("Subject"))
            sender = _decode(msg.get("From"))
            date = _decode(msg.get("Date"))
            atts = _attachments(msg)
            haystack = f"{subject} {sender} {' '.join(atts)}".lower()
            is_roster = any(h in haystack for h in ROSTER_HINTS) and any(
                a.lower().endswith((".docx", ".doc", ".pdf")) for a in atts
            )
            if is_roster:
                roster_hits += 1
            print(f"\n  [{uid.decode()}] {date}")
            print(f"      from: {sender}")
            print(f"      subj: {subject}")
            print(f"      atts: {atts or 'none'}")
            if is_roster:
                print("      >>> LOOKS LIKE A JAIL ROSTER (this is what the pipeline needs)")

        print(f"\n  roster-looking messages in window: {roster_hits}")
        if not roster_hits:
            print("  -> no roster attachment in this window: the email is not reaching "
                  "this mailbox (wrong address, a client rule moved it, or the sender stopped).")
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only inbound mailbox inspector.")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--folder", default="INBOX")
    args = ap.parse_args()

    accounts = _accounts()
    if not accounts:
        print("No IMAP account configured (MB_EMAIL_USER / MB_EMAIL_PASSWORD).")
        return 2

    rc = 0
    for host, user, pwd, port in accounts:
        rc |= inspect(host, user, pwd, port, args.days, args.limit, args.folder)
    return rc


if __name__ == "__main__":
    sys.exit(main())
