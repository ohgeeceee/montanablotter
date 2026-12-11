"""Re-file already-consumed mail into outcome folders.

The workers file new mail as they go (see ``core/mail_routing.py``), but the
mailbox accumulated months of mixed mail in a single ``INBOX.Processed``
folder before that existed. This module walks a folder, classifies each
message (using ``ingestion_jobs.status`` when the Message-ID is known, then
the message shape), and moves it to the folder its outcome deserves.

Used by ``scripts/ops/organize_mailbox.py`` and by the admin mail page's
"Organize processed mail" action, so both paths behave identically.

Dry-run by default at the CLI level; the caller decides.
"""

from __future__ import annotations

import contextlib
import email
import imaplib
import logging
import sqlite3
from collections import Counter
from typing import Callable

import config
from core import mail_routing

log = logging.getLogger(__name__)

# Folders that hold mail the worker already consumed and that therefore
# deserve re-filing: the inbox leftovers and the old single "Processed" pile
# that predates outcome-based filing.
def default_source_folders() -> tuple[str, ...]:
    return ("INBOX", config.PROCESSED_FOLDER)


# Destination folders never get re-filed into themselves.
def _destinations() -> set[str]:
    return set(mail_routing.folder_names().values()) | {config.PROCESSED_FOLDER}


def _quote(name: str) -> str:
    return mail_routing.imap_name(name)


def db_status_for_message(message_id: str) -> str | None:
    """Return the latest ingestion_jobs.status for a Message-ID, if any."""
    message_id = (message_id or "").strip()
    if not message_id:
        return None
    try:
        conn = sqlite3.connect(config.DB_PATH, timeout=15)
    except Exception:
        return None
    try:
        row = conn.execute(
            """
            SELECT ij.status
              FROM ingestion_jobs ij
              JOIN source_documents sd ON sd.id = ij.source_document_id
             WHERE sd.source_message_id = ?
             ORDER BY ij.id DESC
             LIMIT 1
            """,
            (message_id,),
        ).fetchone()
        return (row[0] or "").lower() if row else None
    except Exception:
        return None
    finally:
        conn.close()


def _fetch_message(mail, uid: bytes):
    status, data = mail.uid("FETCH", uid, "(RFC822)")
    if status != "OK":
        return None
    for part in data or []:
        if isinstance(part, tuple):
            return email.message_from_bytes(part[1])
    return None


def organize_folder(
    mail: imaplib.IMAP4_SSL,
    source_folder: str,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Move every message in ``source_folder`` to its outcome folder.

    Returns ``{"folder": source, "scanned": n, "moved": {...}, "kept": n}``.
    Destination folders are created as needed. In dry-run mode nothing is
    copied or deleted.
    """
    mail_routing.ensure_folders(mail)
    status, _ = mail.select(_quote(source_folder))  # read-write: we delete
    if status != "OK":
        return {"folder": source_folder, "scanned": 0, "moved": {}, "kept": 0,
                "error": "select failed"}

    status, found = mail.uid("SEARCH", None, "ALL")
    uids = found[0].split() if (status == "OK" and found and found[0]) else []
    if limit:
        uids = uids[-limit:]

    moved: Counter = Counter()
    kept = 0
    scanned = 0
    for uid in uids:
        msg = _fetch_message(mail, uid)
        if msg is None:
            kept += 1
            continue
        scanned += 1
        message_id = (msg.get("Message-ID") or "").strip()
        kind = mail_routing.classify(
            msg,
            outcome=None,
            db_status=db_status_for_message(message_id) if message_id else None,
        )
        dest = mail_routing.folder_for(kind)
        if folder_key(dest) == folder_key(source_folder):
            kept += 1
            continue
        if dry_run:
            moved[mail_routing.label(kind)] += 1
            if progress:
                progress(
                    f"  [{source_folder}] {mail_routing.label(kind)}: "
                    f"{(msg.get('Subject') or '')[:70]!r}"
                )
            continue
        try:
            mail.uid("COPY", uid, _quote(dest))
        except Exception as exc:
            log.warning("COPY %s -> %s failed: %s", uid, dest, exc)
            kept += 1
            continue
        mail.uid("STORE", uid, "+FLAGS", "\\Deleted")
        moved[mail_routing.label(kind)] += 1

    if not dry_run:
        with contextlib.suppress(Exception):
            mail.expunge()

    return {
        "folder": source_folder,
        "scanned": scanned,
        "moved": dict(moved),
        "kept": kept,
    }


def folder_key(name: str) -> str:
    """Compare folder names without caring about INBOX./ quoting or case."""
    return (name or "").strip().strip('"').replace("INBOX.", "", 1).lower()


def folder_census(mail: imaplib.IMAP4_SSL) -> list[dict]:
    """Message counts for every folder the filing policy knows about.

    Only the policy's folders (plus INBOX) are counted: a census is read on
    every admin page load, and COUNTING every folder on a large mailbox is
    slower than the page deserves.
    """
    names = ["INBOX"] + sorted(set(mail_routing.folder_names().values()))
    out = []
    for name in names:
        entry = {"folder": name, "count": None}
        status, _ = mail.select(_quote(name), readonly=True)
        if status != "OK":
            out.append(entry)
            continue
        status, found = mail.uid("SEARCH", None, "ALL")
        if status == "OK":
            entry["count"] = len(found[0].split()) if found and found[0] else 0
        out.append(entry)
    return out


def organize_mailbox(worker, *, dry_run: bool = True, folders=None, limit=None,
                     progress=None) -> list[dict]:
    """Run the re-filer over every configured account.

    ``worker`` is an EmailWorker (or subclass); its IMAP accounts and connect
    helper are reused so the CLI and the admin action share one code path.
    """
    results = []
    explicit_sources = list(folders or [])
    sources = explicit_sources or default_source_folders()
    destinations = _destinations()
    for account in worker.accounts:
        mail = worker._connect_imap(account)
        try:
            for folder in sources:
                # With default sources, never walk a *destination* (that shuffles
                # already-filed mail forever); an explicit --folder is honoured
                # so a misfiled message can be sent back through the policy.
                is_destination = folder_key(folder) in {folder_key(d) for d in destinations}
                if not explicit_sources and is_destination \
                        and folder_key(folder) != folder_key(config.PROCESSED_FOLDER):
                    continue
                result = organize_folder(
                    mail, folder, dry_run=dry_run, limit=limit, progress=progress
                )
                result["account"] = account.label
                results.append(result)
        finally:
            with contextlib.suppress(Exception):
                mail.close()
            with contextlib.suppress(Exception):
                mail.logout()
    return results
