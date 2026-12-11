#!/usr/bin/env python3
"""Read-only mailbox folder census.

Prints every IMAP folder on the configured inbound account with its message
count and the date of the newest message, so "the inbox is empty" can be told
apart from "mail was filed into Processed" or "a client rule moved it".

For INBOX and the Processed folder it also tallies senders in a window and can
dump the newest subjects. Never moves mail, never prints the password.
"""

from __future__ import annotations

import argparse
import base64
import email
import imaplib
import os
import re
import ssl
import sys
from collections import Counter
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


def _decode(value) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '\\"') + '"'


def _unquote(name: str) -> str:
    name = name.strip()
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        name = name[1:-1].replace('\\"', '"')
    return name


def _imap_utf7_decode(name: str) -> str:
    """Decode IMAP modified-UTF-7 folder names so they print readably."""
    out, i = [], 0
    while i < len(name):
        if name[i] == "&":
            j = name.find("-", i)
            if j == -1:
                out.append(name[i:])
                break
            chunk = name[i + 1:j]
            if not chunk:
                out.append("&")
            else:
                try:
                    out.append(base64.b64decode(chunk + "===").decode("utf-16-be"))
                except Exception:
                    out.append(name[i:j + 1])
            i = j + 1
        else:
            out.append(name[i])
            i += 1
    return "".join(out)


def _headers(mail, uid: bytes) -> email.message.Message | None:
    _, payload = mail.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
    for part in payload or []:
        if isinstance(part, tuple):
            return email.message_from_bytes(part[1])
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--subjects", type=int, default=0, help="print newest N subjects per folder")
    args = ap.parse_args()

    user = (os.getenv("MB_EMAIL_USER") or "").strip()
    pwd = (os.getenv("MAILBOX_PASSWORD") or os.getenv("MB_EMAIL_PASSWORD") or "").strip()
    host = (os.getenv("MB_IMAP_SERVER") or "mail.dreamhost.com").strip()
    port = int(os.getenv("MB_IMAP_PORT") or 993)
    if not (user and pwd):
        print("no inbound account configured")
        return 2

    print(f"=== {user} @ {host}:{port}")
    mail = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=30)
    mail.login(user, pwd)
    print("  LOGIN OK")

    typ, data = mail.list()
    folders = []
    if typ == "OK":
        for raw in data or []:
            line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
            m = re.search(r'\)\s+"(?P<delim>[^"]*)"\s+(?P<name>.+)$', line)
            folders.append(_unquote(m.group("name")) if m else line)
    print(f"  folders: {len(folders)}\n")

    since = (datetime.now() - timedelta(days=args.days)).strftime("%d-%b-%Y")
    for name in folders:
        typ, _ = mail.select(_quote(name), readonly=True)
        if typ != "OK":
            print(f"  {_imap_utf7_decode(name):36s} SELECT FAILED")
            continue
        _, exists = mail.search(None, "ALL")
        nums = exists[0].split() if exists and exists[0] else []
        newest = ""
        if nums:
            _, head = mail.fetch(nums[-1], "(INTERNALDATE)")
            for part in head or []:
                raw = part[0] if isinstance(part, tuple) else part
                if isinstance(raw, bytes):
                    m = re.search(r'INTERNALDATE "([^"]+)"', raw.decode(errors="replace"))
                    if m:
                        newest = m.group(1)
                        break
        print(f"  {_imap_utf7_decode(name):36s} {len(nums):6d} msg   newest={newest or '-'}")

        if not nums:
            continue
        _, found = mail.uid("SEARCH", None, f'(SINCE "{since}")')
        uids = found[0].split() if found and found[0] else []
        senders: Counter = Counter()
        subjects = []
        for uid in uids[-400:]:
            msg = _headers(mail, uid)
            if msg is None:
                continue
            senders[_decode(msg.get("From"))] += 1
            subjects.append(_decode(msg.get("Subject")))
        print(f"      since {since}: {len(uids)} msg, {len(senders)} distinct senders")
        for addr, n in senders.most_common(args.top):
            print(f"        {n:4d}  {addr}")
        if args.subjects:
            print("      newest subjects:")
            for s in subjects[-args.subjects:]:
                print(f"        - {s}")

    try:
        mail.close()
    except Exception:
        pass
    mail.logout()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
