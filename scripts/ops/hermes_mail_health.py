#!/usr/bin/env python3
"""Read-only health checks for the mtblotter inbound-mail intake pipeline.

Detects silent failures in the path: agency mail -> IMAP -> email_worker ->
RQ ingestion queue -> workers -> blotter.db, plus the admin alert path.

READ-ONLY GUARANTEES
-------------------
* No mail is moved, copied, deleted, flagged, or expunged. Every mailbox
  selection uses ``readonly=True`` and every fetch uses ``BODY.PEEK`` or a
  metadata-only item (``INTERNALDATE`` / ``BODYSTRUCTURE``).
* Message bodies are never fetched (``BODY[]`` / ``BODY[TEXT]`` are not used),
  so this script cannot leak or ingest message content.
* The production database is never opened or written.
* Default mode sends nothing. ``--send-test`` is explicit and sends exactly
  one plain-text message, only to recipients in ``MB_ADMIN_ALERT_EMAILS``
  that are not the intake mailbox; it refuses if that would mean sending to
  the intake mailbox.

Exit codes
----------
0  no critical failures (warnings may be present)
1  critical failure: IMAP or SMTP auth fails, Review backlog > 20 older than
   24h, ingestion queue depth > 0 with no RQ worker, or
   MB_ADMIN_ALERT_EMAILS unset / containing the intake mailbox
2  inconclusive or config error (including a job_runner alert path that is
   statically configured to fail silently)

Run with the app virtualenv, e.g.:
    /opt/montanablotter/venv/bin/python3 scripts/ops/hermes_mail_health.py

Watchdog mode (Redis-only, used by the 15-minute cron entry):
    .../hermes_mail_health.py --only queue --alert-on-problem
  Checks just the ingestion queue and emails MB_ADMIN_ALERT_EMAILS when the
  queue is critical (non-empty with no worker, or job records missing) or a
  warning (worker down with an idle queue). Never sends to the intake mailbox.
"""

from __future__ import annotations

import argparse
import imaplib
import re
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header
from email.mime.text import MIMEText
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APP_ROOT))

try:
    import config  # noqa: E402  (loads .env defaults like the worker)
    from core import mail_routing  # noqa: E402
except Exception as exc:  # pragma: no cover - config is always present in the app
    print(f"CONFIG ERROR: cannot import app config/mail_routing: {type(exc).__name__}: {exc}")
    raise SystemExit(2)

REVIEW_BACKLOG_CRITICAL = 20
QUEUE_SAMPLE = 50
INBOX_SCAN_CAP = 300
STALE_QUEUE_MINUTES = 30
AUTH_TIMEOUT = 25
CONNECT_TIMEOUT = 30


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


@dataclass
class Result:
    key: str
    status: str  # PASS / FAIL / WARN / INFO / CONFIG / INCONCLUSIVE
    detail: str
    critical: bool = False
    action: str = ""


def _is_placeholder(value: str) -> bool:
    value = (value or "").strip()
    if not value:
        return True
    if set(value) <= {"*"}:
        return True
    return value.lower() in {
        "changeme",
        "change-me",
        "change_me",
        "replace-me",
        "replace_me",
        "password",
        "dummy",
        "none",
    }


def _auth_label(ok: bool, err: str) -> str:
    return "PASS" if ok else "FAIL" + (f" ({err})" if err else "")


def _pw_info(value: str) -> str:
    value = value or ""
    return f"pw len={len(value)} placeholder={'yes' if _is_placeholder(value) else 'no'}"


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _short(value: str, limit: int = 60) -> str:
    value = " ".join((value or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _domain(address: str) -> str:
    raw = parseaddr(address or "")[1].strip().lower()
    return raw.rsplit("@", 1)[1] if "@" in raw else (raw or "unknown")


def _parse_header_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_rq_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _age(dt: datetime | None) -> str:
    if dt is None:
        return "?"
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < 0:
        return "future"
    if secs < 3600:
        return f"{int(secs // 60)}m"
    if secs < 86400:
        return f"{int(secs // 3600)}h"
    return f"{int(secs // 86400)}d"


def _fmt_dt(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%MZ") if dt else "?"


def _quote(name: str) -> str:
    name = name or ""
    if re.fullmatch(r"[A-Za-z0-9._-]+", name):
        return name
    return '"' + name.replace('"', '\\"') + '"'


def _unquote(name: str) -> str:
    name = (name or "").strip()
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        name = name[1:-1].replace('\\"', '"')
    return name


def _imap_utf7_decode(name: str) -> str:
    """Decode IMAP modified UTF-7 folder names for readable output."""
    out: list[str] = []
    i = 0
    while i < len(name):
        if name[i] != "&":
            out.append(name[i])
            i += 1
            continue
        j = name.find("-", i)
        if j == -1:
            out.append(name[i:])
            break
        chunk = name[i + 1 : j]
        if not chunk:
            out.append("&")
        else:
            try:
                out.append(__import__("base64").b64decode(chunk + "===").decode("utf-16-be"))
            except Exception:
                out.append(name[i : j + 1])
        i = j + 1
    return "".join(out)


def _mailbox_folders(mail: imaplib.IMAP4_SSL) -> list[str]:
    try:
        typ, data = mail.list()
    except Exception:
        return []
    if typ != "OK":
        return []
    names: list[str] = []
    for raw in data or []:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        matches = re.findall(r'"((?:[^"\\]|\\.)*)"', line)
        name = _unquote(matches[-1]) if matches else line
        names.append(_imap_utf7_decode(name))
    return names


def _select_count(mail: imaplib.IMAP4_SSL, folder: str) -> int | None:
    typ, _ = mail.select(_quote(folder), readonly=True)
    if typ != "OK":
        return None
    typ, data = mail.uid("SEARCH", None, "ALL")
    if typ != "OK":
        return None
    if not data or not data[0]:
        return 0
    return len(data[0].split())


def _fetch_internaldate(mail: imaplib.IMAP4_SSL, uid: str) -> datetime | None:
    try:
        typ, data = mail.uid("FETCH", uid, "(INTERNALDATE)")
    except Exception:
        return None
    if typ != "OK" or not data:
        return None
    chunks: list[bytes] = []
    for item in data:
        if isinstance(item, tuple):
            for part in item:
                if isinstance(part, bytes):
                    chunks.append(part)
        elif isinstance(item, bytes):
            chunks.append(item)
    raw = b" ".join(chunks)
    match = re.search(rb'INTERNALDATE\s+"([^"]+)"', raw)
    if not match:
        return None
    return _parse_header_date(match.group(1).decode("utf-8", errors="replace"))


def _parse_structure_attachments(raw: bytes | str) -> list[str]:
    """Extract attachment filenames from a BODYSTRUCTURE response (metadata only)."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    pattern = re.compile(
        r'"([^"]*\.(?:pdf|doc|docx|xls|xlsx|csv|jpg|jpeg|png|tif|tiff))"',
        re.I,
    )
    found: list[str] = []
    seen: set[str] = set()
    for match in pattern.finditer(text):
        name = match.group(1).strip()
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            found.append(name)
    return found


def _fetch_structure(mail: imaplib.IMAP4_SSL, uid: str) -> list[str]:
    """Fetch BODYSTRUCTURE (attachment names/sizes, never the body)."""
    try:
        typ, data = mail.uid("FETCH", uid, "BODYSTRUCTURE")
    except Exception:
        return []
    if typ != "OK" or not data:
        return []
    chunks: list[bytes] = []
    for item in data:
        if isinstance(item, tuple):
            for part in item:
                if isinstance(part, bytes):
                    chunks.append(part)
        elif isinstance(item, bytes):
            chunks.append(item)
    return _parse_structure_attachments(b" ".join(chunks))


def _fetch_headers(mail: imaplib.IMAP4_SSL, uid: str) -> dict[str, str] | None:
    """Fetch only FROM/SUBJECT/DATE headers (BODY.PEEK, no body, no flags)."""
    try:
        typ, data = mail.uid(
            "FETCH",
            uid,
            "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])",
        )
    except Exception:
        return None
    if typ != "OK" or not data:
        return None
    chunks: list[bytes] = []
    for item in data:
        if isinstance(item, tuple):
            for part in item:
                if isinstance(part, bytes) and b":" in part[:200]:
                    chunks.append(part)
        elif isinstance(item, bytes) and b":" in item[:200]:
            chunks.append(item)
    raw = b"".join(chunks)
    if b"From:" not in raw and b"Subject:" not in raw:
        return None
    try:
        msg = message_from_bytes(raw)
    except Exception:
        return None
    return {
        "from": msg.get("From") or "",
        "subject": msg.get("Subject") or "",
        "date": msg.get("Date") or "",
    }


# ---------------------------------------------------------------------------
# Configuration / accounts
# ---------------------------------------------------------------------------


@dataclass
class Account:
    label: str
    user: str
    password: str
    server: str
    port: int


def _configured_accounts() -> list[Account]:
    """Mirror email_worker.EmailWorker._load_accounts without instantiating it.

    Instantiating EmailWorker creates the upload directory; this static helper
    only reads config and keeps the health script side-effect free.
    """
    accounts: list[Account] = []

    def add(
        label: str,
        user: str | None,
        password: str | None,
        server: str | None,
        port: int | None,
        default_server: str,
    ) -> None:
        user = (user or "").strip()
        password = password or ""
        if not user or not password:
            return
        accounts.append(
            Account(
                label=label,
                user=user,
                password=password,
                server=(server or default_server).strip(),
                port=int(port or 993),
            )
        )

    add(
        "ionos",
        getattr(config, "EMAIL_USER", ""),
        getattr(config, "EMAIL_PASSWORD", ""),
        getattr(config, "IMAP_SERVER", ""),
        getattr(config, "IMAP_PORT", 993),
        "imap.ionos.com",
    )
    add(
        "gmail",
        getattr(config, "GMAIL_IMAP_USER", ""),
        getattr(config, "GMAIL_IMAP_PASSWORD", ""),
        getattr(config, "GMAIL_IMAP_SERVER", ""),
        getattr(config, "GMAIL_IMAP_PORT", 993),
        "imap.gmail.com",
    )
    add(
        "advertising",
        getattr(config, "ADVERTISING_IMAP_USER", ""),
        getattr(config, "ADVERTISING_IMAP_PASSWORD", ""),
        getattr(config, "ADVERTISING_IMAP_SERVER", ""),
        getattr(config, "ADVERTISING_IMAP_PORT", 993),
        "imap.ionos.com",
    )
    return accounts


def _intake_addresses() -> set[str]:
    out: set[str] = set()
    for key in ("EMAIL_USER", "SMTP_USER", "ROSTER_SMTP_USER"):
        value = (getattr(config, key, "") or "").strip().lower()
        if value and "@" in value:
            out.add(value)
    return out


def _connect_imap(account: Account) -> imaplib.IMAP4_SSL:
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            mail = imaplib.IMAP4_SSL(
                account.server,
                account.port,
                ssl_context=ssl.create_default_context(),
                timeout=CONNECT_TIMEOUT,
            )
            mail.login(account.user, account.password)
            return mail
        except Exception as exc:  # noqa: BLE001 - report type only
            last_exc = exc
            if attempt < 2:
                time.sleep(2**attempt)
    assert last_exc is not None
    raise last_exc


def _imap_login(server: str, port: int, user: str, password: str) -> tuple[bool, str]:
    try:
        ctx = ssl.create_default_context()
        with imaplib.IMAP4_SSL(server, port, ssl_context=ctx, timeout=AUTH_TIMEOUT) as mail:
            mail.login(user, password)
            typ, _ = mail.select("INBOX", readonly=True)
            if typ != "OK":
                return False, "SELECT-INBOX-NO"
            return True, ""
    except Exception as exc:  # noqa: BLE001 - error class only, never the secret
        return False, type(exc).__name__


def _smtp_login(server: str, port: int, user: str, password: str) -> tuple[bool, str]:
    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP(server, port, timeout=AUTH_TIMEOUT) as smtp:
            smtp.starttls(context=ctx)
            smtp.login(user, password)
        return True, ""
    except Exception as exc:  # noqa: BLE001 - error class only, never the secret
        return False, type(exc).__name__


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def check_credential_presence() -> Result:
    parts = []
    for name in ("EMAIL_PASSWORD", "SMTP_PASSWORD", "ROSTER_SMTP_PASSWORD"):
        value = getattr(config, name, "") or ""
        parts.append(f"{name} len={len(value)} placeholder={'yes' if _is_placeholder(value) else 'no'}")
    ok = bool((getattr(config, "EMAIL_USER", "") or "").strip() and (getattr(config, "SMTP_USER", "") or "").strip())
    return Result(
        "CRED PRESENCE",
        "INFO" if ok else "CONFIG",
        "; ".join(parts),
        action="" if ok else "Set MB_EMAIL_USER/MB_EMAIL_PASSWORD and MB_SMTP_USER/MB_SMTP_PASSWORD at /admin/system/mail",
    )


def check_imap(accounts: list[Account]) -> Result:
    if not accounts:
        return Result(
            "IMAP auth",
            "CONFIG",
            "no IMAP account configured (MB_EMAIL_USER/PASSWORD or Gmail/advertising envs)",
            action="Set inbound IMAP credentials at /admin/system/mail",
        )

    primary = accounts[0]
    parts: list[str] = []
    any_ok = False
    for account in accounts:
        ok, err = _imap_login(account.server, account.port, account.user, account.password)
        parts.append(
            f"{account.label}@{account.server}:{account.port} {_auth_label(ok, err)}"
        )
        any_ok = any_ok or ok

    # If the primary account cannot authenticate, try the alternate hosts the
    # existing diagnostics use (same credential, different mail provider endpoint).
    if not any_ok:
        for host in ("imap.dreamhost.com", "imap.ionos.com"):
            if host == primary.server:
                continue
            ok, err = _imap_login(host, 993, primary.user, primary.password)
            parts.append(f"alt {host} {_auth_label(ok, err)}")
            any_ok = any_ok or ok

    detail = "; ".join(parts) + f"; primary {_pw_info(primary.password)}"
    if any_ok:
        return Result("IMAP auth", "PASS", detail)
    return Result(
        "IMAP auth",
        "FAIL",
        detail,
        critical=True,
        action="Run scripts/ops/diag_imap.py and scripts/ops/diag_mail_creds.py; fix credentials at /admin/system/mail",
    )


def check_smtp() -> Result:
    user = (getattr(config, "SMTP_USER", "") or "").strip()
    password = getattr(config, "SMTP_PASSWORD", "") or ""
    server = (getattr(config, "SMTP_SERVER", "") or "").strip()
    port = int(getattr(config, "SMTP_PORT", 587) or 587)
    if not user or not password or not server:
        return Result(
            "SMTP auth",
            "CONFIG",
            f"missing SMTP_USER/SMTP_PASSWORD/SMTP_SERVER (user_set={bool(user)} pw={_pw_info(password)} server={server or 'unset'})",
            action="Set SMTP credentials at /admin/system/mail",
        )
    ok, err = _smtp_login(server, port, user, password)
    detail = f"{server}:{port} ({_pw_info(password)})"
    if ok:
        return Result("SMTP auth", "PASS", detail)
    return Result(
        "SMTP auth",
        "FAIL",
        f"{detail} ({err})",
        critical=True,
        action="Run scripts/ops/diag_mail_creds.py; fix SMTP credentials at /admin/system/mail",
    )


def _review_age(mail: imaplib.IMAP4_SSL, folder: str, hours: int = 24, cap: int = 1000) -> dict[str, Any]:
    total = _select_count(mail, folder)
    if total is None:
        return {"total": None, "older": None, "newest": None, "capped": False}
    if total == 0:
        return {"total": 0, "older": 0, "newest": None, "capped": False}
    try:
        typ, data = mail.uid("SEARCH", None, "ALL")
    except Exception:
        return {"total": total, "older": None, "newest": None, "capped": False}
    if typ != "OK" or not data or not data[0]:
        return {"total": total, "older": 0, "newest": None, "capped": False}
    uids = data[0].split()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    older = 0
    newest: datetime | None = None
    capped = len(uids) > cap
    for uid in (uids[-cap:] if capped else uids):
        dt = _fetch_internaldate(mail, uid)
        if dt is None:
            continue
        if dt < cutoff:
            older += 1
        if newest is None or dt > newest:
            newest = dt
    return {"total": total, "older": older, "newest": newest, "capped": capped}


def _scan_inbox(mail: imaplib.IMAP4_SSL, cap: int = INBOX_SCAN_CAP) -> dict[str, Any]:
    """Find records-looking mail in INBOX that still carries a document attachment.

    Only headers and BODYSTRUCTURE are read; bodies are never fetched.
    """
    try:
        typ, _ = mail.select("INBOX", readonly=True)
        if typ != "OK":
            return {"total": None, "hits": [], "scanned": 0, "truncated": False}
        typ, data = mail.uid("SEARCH", None, "ALL")
    except Exception:
        return {"total": None, "hits": [], "scanned": 0, "truncated": False}
    if typ != "OK" or not data or not data[0]:
        return {"total": 0, "hits": [], "scanned": 0, "truncated": False}
    uids = data[0].split()
    total = len(uids)
    if total == 0:
        return {"total": 0, "hits": [], "scanned": 0, "truncated": False}
    truncated = total > cap
    selected = uids[-cap:] if truncated else uids  # newest `cap`
    hits: list[dict[str, Any]] = []
    for uid in reversed(selected):
        uid_str = uid.decode() if isinstance(uid, bytes) else str(uid)
        attachments = _fetch_structure(mail, uid_str)
        document_names = [
            name
            for name in attachments
            if any(name.lower().endswith(ext) for ext in mail_routing.DOCUMENT_EXTENSIONS)
        ]
        if not document_names:
            continue
        headers = _fetch_headers(mail, uid_str)
        if not headers:
            continue
        sender = parseaddr(headers["from"])[1].strip().lower()
        subject = _decode_header(headers["subject"])
        if not mail_routing.looks_like_records_mail(sender=sender, subject=subject):
            continue
        hits.append(
            {
                "uid": uid_str,
                "date": _parse_header_date(headers["date"]),
                "sender": sender,
                "subject": subject,
                "attachments": document_names,
            }
        )
    return {"total": total, "hits": hits, "scanned": len(selected), "truncated": truncated}


def check_folders() -> Result:
    accounts = _configured_accounts()
    if not accounts:
        return Result(
            "FOLDERS",
            "CONFIG",
            "no IMAP account configured; cannot census INBOX/Processed/Notifications",
            action="Set inbound IMAP credentials at /admin/system/mail",
        )

    account = accounts[0]
    try:
        mail = _connect_imap(account)
    except Exception as exc:  # noqa: BLE001
        return Result(
            "FOLDERS",
            "INCONCLUSIVE",
            f"cannot connect/login to {account.server}:{account.port}: {type(exc).__name__}; see IMAP auth",
            action="Run scripts/ops/diag_imap.py",
        )

    try:
        typ, _ = mail.select("INBOX", readonly=True)
        if typ != "OK":
            return Result(
                "FOLDERS",
                "FAIL",
                "cannot SELECT INBOX read-only after successful login",
                critical=True,
                action="Check mailbox quota/status at /admin/system/mail and run scripts/ops/diag_imap.py",
            )

        actual = _mailbox_folders(mail)
        canonical = ["INBOX"] + sorted(set(mail_routing.folder_names().values()))
        targets: list[str] = []
        for name in canonical:
            if name not in targets:
                targets.append(name)
        for name in actual:
            low = name.lower()
            if low.startswith("inbox.processed") or low == "inbox.notifications":
                if name not in targets:
                    targets.append(name)

        counts: dict[str, int | None] = {}
        for name in targets:
            counts[name] = _select_count(mail, name)

        review_name = mail_routing.folder_names()["review"]
        review = _review_age(mail, review_name) if counts.get(review_name) else {
            "total": 0,
            "older": 0,
            "newest": None,
            "capped": False,
        }
        inbox = _scan_inbox(mail, INBOX_SCAN_CAP)

        parts = [f"{name}={counts[name] if counts[name] is not None else 'absent'}" for name in targets]
        detail = " | ".join(parts)
        if review["total"]:
            cap_note = " (capped)" if review["capped"] else ""
            detail += (
                f" | Review older24h={review['older']}/{review['total']}"
                f" newest={_fmt_dt(review['newest'])}{cap_note}"
            )
        if inbox["total"] is not None:
            trunc_note = ", truncated" if inbox["truncated"] else ""
            detail += (
                f" | INBOX roster attachments={len(inbox['hits'])}"
                f" (scanned {inbox['scanned']}/{inbox['total']}{trunc_note})"
            )
            for hit in inbox["hits"][:2]:
                detail += (
                    f" | uid={hit['uid']} age={_age(hit['date'])} from={_domain(hit['sender'])}"
                    f" subj={_short(hit['subject'], 60)!r} att={','.join(hit['attachments'][:2])!r}"
                )

        if review["total"] and (review["older"] or 0) > REVIEW_BACKLOG_CRITICAL:
            return Result(
                "FOLDERS",
                "FAIL",
                detail,
                critical=True,
                action=(
                    "/admin/system/mail -> INBOX.Processed.Review: triage "
                    f"{review['older']} items older than 24h (limit 20); re-file or archive"
                ),
            )
        if inbox["hits"] or (review["total"] and (review["older"] or 0) > 0):
            return Result(
                "FOLDERS",
                "WARN",
                detail,
                action=(
                    "Inspect INBOX roster-looking mail and Review items; do not move mail from this script. "
                    "If the worker is stuck, run email_worker.py --mode queue during a maintenance window."
                ),
            )
        return Result("FOLDERS", "PASS", detail)
    finally:
        try:
            mail.logout()
        except Exception:
            pass


def _decode_ids(ids: list[str | bytes]) -> list[str]:
    """Normalize Redis id values to ``str``.

    ``redis-py`` returns ``bytes`` when the connection was built with
    ``decode_responses=False`` (and some callers construct RQ queues that way).
    Feeding those bytes into ``rq:job:<id>`` produces the repr ``b'...'`` and
    every lookup misses, which made a healthy queue look orphaned.
    """
    decoded: list[str] = []
    for value in ids:
        if isinstance(value, (bytes, bytearray)):
            decoded.append(bytes(value).decode("utf-8", "replace"))
        else:
            decoded.append(str(value))
    return decoded


def _sample_ids(ids: list[str | bytes], limit: int) -> list[str]:
    ids = _decode_ids(ids)
    if len(ids) <= limit:
        return ids
    if limit <= 2:
        return [ids[0], ids[-1]]
    step = (len(ids) - 1) / (limit - 1)
    sampled = {ids[0], ids[-1]}
    for i in range(limit):
        sampled.add(ids[min(len(ids) - 1, int(i * step))])
    return [ids[i] for i in sorted(i for i in range(len(ids)) if ids[i] in sampled)]


def _bytes_connection(conn):
    """A redis-py client for the same server/db returning bytes.

    RQ stores job payloads as binary (pickle), so a ``decode_responses=True``
    client raises ``UnicodeDecodeError`` on ``HGETALL rq:job:<id>``. Reading the
    hash with a bytes client and decoding the fields keeps the check correct for
    both connection styles (and for Redis clients built either way).
    """
    from redis import Redis

    try:
        kwargs = dict(conn.connection_pool.connection_kwargs)
    except Exception:  # noqa: BLE001 - fake/stub connections in tests
        kwargs = {}
    kwargs["decode_responses"] = False
    return Redis(**kwargs)


def _fetch_job_hash(bytes_conn, job_id: str) -> dict[str, str]:
    try:
        raw = bytes_conn.hgetall(f"rq:job:{job_id}")
    except Exception:  # noqa: BLE001 - missing job or Redis error
        return {}
    return {
        (key.decode("utf-8", "replace") if isinstance(key, (bytes, bytearray)) else str(key)):
        (value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value))
        for key, value in raw.items()
    }


def check_queue() -> Result:
    try:
        from rq import Worker

        from core.queue_config import ingestion_q
    except Exception as exc:  # noqa: BLE001
        return Result(
            "QUEUE",
            "INCONCLUSIVE",
            f"RQ/Redis unavailable: {type(exc).__name__}: {exc}",
            action="Check Redis at 127.0.0.1:6379 and that the app venv has rq/redis installed",
        )

    try:
        depth = len(ingestion_q)
        workers = Worker.all(queue=ingestion_q)
        worker_count = len(workers)
        conn = ingestion_q.connection
        key = f"rq:queue:{ingestion_q.name}"
        ids = conn.lrange(key, 0, -1) if depth else []
        # lrange yields bytes on decode_responses=False connections; the sampler
        # decodes before any rq:job:<id> lookup is built.
        sample = _sample_ids(ids, QUEUE_SAMPLE)
        bytes_conn = _bytes_connection(conn)
        present = 0
        oldest: datetime | None = None
        for job_id in sample:
            job_hash = _fetch_job_hash(bytes_conn, job_id)
            if not job_hash:
                continue
            present += 1
            created = _parse_rq_time(job_hash.get("created_at") or job_hash.get("enqueued_at"))
            if created and (oldest is None or created < oldest):
                oldest = created

        detail = f"depth={depth} workers={worker_count}"
        if worker_count:
            detail += f" ({', '.join(w.name for w in workers[:2])})"
        detail += f" sampled_job_records={present}/{len(sample)}"
        if oldest is not None:
            detail += f" oldest_job={_age(oldest)} ago"
        if depth == 0:
            if worker_count == 0:
                return Result(
                    "QUEUE",
                    "WARN",
                    "empty ingestion queue; workers=0",
                    action=(
                        "Check the montanablotter-rq-ingestion systemd user unit "
                        "(`systemctl --user status montanablotter-rq-ingestion`) — the "
                        "queue is idle but no worker is draining it."
                    ),
                )
            return Result("QUEUE", "PASS", f"empty ingestion queue; workers={worker_count}")
        if sample and present == 0:
            # Every sampled entry is gone: the queue holds ids with no job
            # records (lost/expired job keys) — the queue is orphaned, not just
            # busy. This must not depend on whether a worker happens to be up.
            return Result(
                "QUEUE",
                "FAIL",
                detail + " — orphaned/stale: sampled queue entries have no job records",
                critical=True,
                action=(
                    "Check worker liveness and Redis persistence; if job records are "
                    "missing the queue is orphaned — drain via ingestion_jobs, do not "
                    "blind-requeue."
                ),
            )
        if present < len(sample):
            return Result(
                "QUEUE",
                "WARN",
                detail + f" — {len(sample) - present} sampled job record(s) missing",
                action="Check worker liveness/logs and Redis key TTLs.",
            )
        if worker_count == 0:
            return Result(
                "QUEUE",
                "FAIL",
                detail,
                critical=True,
                action=(
                    "Start an RQ worker for queue 'ingestion' "
                    "(venv/bin/rq worker ingestion --url redis://127.0.0.1:6379/0); "
                    "check logs/mail.log."
                ),
            )
        if oldest is not None and (datetime.now(timezone.utc) - oldest).total_seconds() > STALE_QUEUE_MINUTES * 60:
            return Result(
                "QUEUE",
                "WARN",
                detail + " — oldest job older than 30m",
                action="Check worker liveness/logs; the queue is processing slowly.",
            )
        return Result("QUEUE", "PASS", detail)
    except Exception as exc:  # noqa: BLE001
        return Result(
            "QUEUE",
            "INCONCLUSIVE",
            f"RQ query failed: {type(exc).__name__}: {exc}",
            action="Check Redis reachability at 127.0.0.1:6379",
        )


def check_alerts() -> Result:
    recipients = tuple(getattr(config, "ADMIN_ALERT_EMAILS", ()) or ())
    intake = _intake_addresses()
    if not recipients:
        return Result(
            "ALERTS",
            "FAIL",
            "MB_ADMIN_ALERT_EMAILS is unset/empty; job_runner/collect_alert_recipients fall back to "
            "SMTP_USER (the intake mailbox), so failure alerts would go to the broken intake mailbox",
            critical=True,
            action=(
                "/admin/system/mail: set MB_ADMIN_ALERT_EMAILS to a monitored non-intake address; "
                "do not rely on the SMTP_USER fallback"
            ),
        )
    invalid = [addr for addr in recipients if "@" not in (addr or "")]
    if invalid:
        return Result(
            "ALERTS",
            "FAIL",
            f"invalid alert recipient(s): {invalid!r}",
            critical=True,
            action="/admin/system/mail: fix MB_ADMIN_ALERT_EMAILS (comma-separated addresses)",
        )
    overlap = sorted({addr.strip().lower() for addr in recipients} & intake)
    if overlap:
        return Result(
            "ALERTS",
            "FAIL",
            f"recipient(s) equal the intake mailbox: {', '.join(overlap)}; alerts would go to the broken intake mailbox",
            critical=True,
            action="/admin/system/mail: remove the intake address from MB_ADMIN_ALERT_EMAILS and use a monitored external address",
        )
    return Result(
        "ALERTS",
        "PASS",
        f"{len(recipients)} recipient(s): {', '.join(recipients)}; none equals the intake mailbox",
    )


def check_job_runner_alert_path() -> Result:
    """Static audit of job_runner.py / services/alerts/legacy.py.

    job_runner records the child's exit code and returns it; an alert send
    failure is logged/stderr-only and does not change that return. The no-
    recipient path also writes stderr only. The recipient collector falls
    back to SMTP_USER (the intake mailbox). Those are silent-failure shapes.
    """
    issues: list[str] = []
    try:
        runner = (APP_ROOT / "job_runner.py").read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return Result(
            "JOB RUNNER ALERT PATH",
            "INCONCLUSIVE",
            f"cannot read job_runner.py: {type(exc).__name__}: {exc}",
            action="Verify the app checkout/job_runner.py path",
        )

    if "_maybe_send_alert" not in runner:
        issues.append("no _maybe_send_alert hook")
    if "return exit_code or 0" in runner and "alert_ok" not in runner and "alert_status" not in runner:
        issues.append("main returns the child exit_code; alert send failure does not change it")
    if "job_runner alert: no recipients configured" in runner and "sys.stderr.write" in runner:
        issues.append("no-recipient path writes stderr only (no nonzero exit)")
    if "SMTP_USER" in runner and "fallback" in runner.lower():
        issues.append("job_runner fallback recipients include SMTP_USER (intake mailbox)")

    legacy_path = APP_ROOT / "services" / "alerts" / "legacy.py"
    try:
        legacy = legacy_path.read_text(encoding="utf-8")
        if "SMTP_USER" in legacy and ("fallback" in legacy.lower() or "recipients" in legacy.lower()):
            issues.append("collect_alert_recipients falls back to SMTP_USER (intake mailbox)")
    except Exception:  # noqa: BLE001
        pass

    if issues:
        return Result(
            "JOB RUNNER ALERT PATH",
            "CONFIG",
            "SILENT-FAILURE RISK PRESENT (static): " + "; ".join(issues),
            action=(
                "Fix job_runner to exit nonzero / alert when an alert send fails, monitor "
                "'job_runner alert:' log lines, and set a non-intake MB_ADMIN_ALERT_EMAILS"
            ),
        )
    return Result("JOB RUNNER ALERT PATH", "PASS", "alert hook and exit propagation look explicit")


# ---------------------------------------------------------------------------
# Optional explicit test send
# ---------------------------------------------------------------------------


def _send_plain(recipients: tuple[str, ...], subject: str, body: str) -> Result:
    """Send one plain-text message to admin recipients (never the intake box)."""
    intake = _intake_addresses()
    targets = [addr.strip().lower() for addr in recipients if addr and "@" in addr]
    if not targets:
        return Result(
            "ALERT",
            "CONFIG",
            "MB_ADMIN_ALERT_EMAILS is unset/empty; refusing to fall back to the intake mailbox",
            action="/admin/system/mail: set MB_ADMIN_ALERT_EMAILS to a monitored non-intake address",
        )
    overlap = sorted(set(targets) & intake)
    if overlap:
        return Result(
            "ALERT",
            "CONFIG",
            f"refusing to send: recipient(s) equal the intake mailbox: {', '.join(overlap)}",
            action="/admin/system/mail: remove the intake address, then rerun",
        )
    smtp_user = (getattr(config, "SMTP_USER", "") or "").strip()
    smtp_password = getattr(config, "SMTP_PASSWORD", "") or ""
    smtp_server = (getattr(config, "SMTP_SERVER", "") or "").strip()
    smtp_port = int(getattr(config, "SMTP_PORT", 587) or 587)
    if not (smtp_user and smtp_password and smtp_server):
        return Result(
            "ALERT",
            "CONFIG",
            "SMTP is not configured; cannot send alert",
            action="Set SMTP credentials at /admin/system/mail",
        )

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = ", ".join(targets)

    print(f"SENDING ALERT EMAIL to: {', '.join(targets)} via {smtp_server}:{smtp_port} as {smtp_user}")
    print(f"Subject: {subject}")
    try:
        with smtplib.SMTP(smtp_server, smtp_port, timeout=AUTH_TIMEOUT) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(smtp_user, smtp_password)
            smtp.sendmail(smtp_user, targets, msg.as_string())
        return Result("ALERT", "PASS", "sent 1 plain-text alert message to configured admin recipient(s) only")
    except Exception as exc:  # noqa: BLE001
        return Result(
            "ALERT",
            "FAIL",
            f"send failed: {type(exc).__name__}",
            critical=True,
            action="Check SMTP credentials/server at /admin/system/mail; run scripts/ops/diag_mail_creds.py",
        )


def send_test(recipients: tuple[str, ...]) -> Result:
    now = datetime.now(timezone.utc)
    subject = f"[Montana Blotter] mail health test {now:%Y-%m-%dT%H:%M:%SZ}"
    body = (
        "This is an automated mail-pipeline health check test message.\n"
        f"Time: {now.isoformat()}\n"
        "Script: scripts/ops/hermes_mail_health.py --send-test\n"
        "This is the only message sent by the health check.\n"
    )
    return _send_plain(recipients, subject, body)


# ---------------------------------------------------------------------------
# Reporting / exit codes
# ---------------------------------------------------------------------------


def _overall(results: list[Result]) -> tuple[str, int]:
    critical = [r for r in results if r.critical]
    config_errors = [r for r in results if r.status in ("CONFIG", "INCONCLUSIVE")]
    warnings = [r for r in results if r.status == "WARN"]
    if critical:
        return "CRITICAL", 1
    if config_errors:
        return "INCONCLUSIVE/CONFIG", 2
    if warnings:
        return "DEGRADED", 0
    return "HEALTHY", 0


def render(results: list[Result], *, send_test: bool) -> str:
    status, code = _overall(results)
    mode = "READ-ONLY (no mail moved/read/sent)" if not send_test else "READ-ONLY CHECKS + EXPLICIT 1-MESSAGE TEST SEND"
    lines = [
        f"mtblotter mail health — {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} — {mode}",
        f"STATUS: {status} (exit {code})",
    ]
    for result in results:
        lines.append(f"[{result.status}] {result.key}: {result.detail}")
    actions: list[str] = []
    for result in results:
        if result.action and result.action not in actions:
            actions.append(result.action)
    lines.append("NEXT: " + (" | ".join(actions) if actions else "No action required; re-run after changes."))
    lines.append("TOOLS: /admin/system/mail | scripts/ops/diag_mail_creds.py | scripts/ops/diag_imap.py")
    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3850] + "\n... (output truncated at ~3.9k chars)"
    return text


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only health checks for the mtblotter inbound-mail intake pipeline."
    )
    parser.add_argument(
        "--send-test",
        action="store_true",  # noqa: E712
        help="send one plain-text test email only to configured MB_ADMIN_ALERT_EMAILS recipients "
        "(refuses if that would target the intake mailbox); says so before sending",
    )
    parser.add_argument(
        "--only",
        choices=("all", "queue"),
        default="all",
        help="run only the named check; 'queue' is Redis-only and is used by the "
        "15-minute queue watchdog (no IMAP/SMTP auth needed)",
    )
    parser.add_argument(
        "--alert-on-problem",
        action="store_true",
        help="email the report to MB_ADMIN_ALERT_EMAILS when a check is critical "
        "(never sends to the intake mailbox); used by the queue watchdog",
    )
    args = parser.parse_args()

    if args.only == "queue":
        results = [check_queue()]
    else:
        accounts = _configured_accounts()
        results = [
            check_credential_presence(),
            check_imap(accounts),
            check_smtp(),
            check_folders(),
            check_queue(),
            check_alerts(),
            check_job_runner_alert_path(),
        ]
    if args.send_test:
        results.append(send_test(tuple(getattr(config, "ADMIN_ALERT_EMAILS", ()) or ())))

    text = render(results, send_test=args.send_test)
    print(text)
    if args.alert_on_problem:
        # The queue watchdog alerts on WARN too: a worker that is down while the
        # queue is idle still needs to be seen. Full-history mode alerts only
        # on critical failures.
        problems = [
            result
            for result in results
            if result.critical
            or (args.only == "queue" and result.status in ("WARN", "INCONCLUSIVE"))
        ]
        if problems:
            subject = (
                f"[Montana Blotter] mail pipeline FAIL "
                f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
            )
            alert = _send_plain(
                tuple(getattr(config, "ADMIN_ALERT_EMAILS", ()) or ()),
                subject,
                text,
            )
            print(f"ALERT: {alert.status}: {alert.detail}")
            if alert.status == "FAIL":
                return 1
    return _overall(results)[1]


if __name__ == "__main__":
    raise SystemExit(main())