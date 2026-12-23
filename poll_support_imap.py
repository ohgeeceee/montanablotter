#!/usr/bin/env python3
"""Poll the support@mtblotter.com inbox and triage new messages.

Design notes:
- This mailbox is separate from the county-blotter ingestion path. Normal
  support mail is claimed by moving it to an IMAP folder, so
  ``email_worker.py`` cannot re-ingest it as a blotter.
- County blotters/rosters are left in INBOX for the existing ingestion
  worker. That includes attachment-only messages (empty body) such as HCSO's
  daily DOCX roster and Havre PD media logs, which the body-only heuristic
  would miss. They are detected by sender domain + PDF/DOCX attachment +
  blotter wording, then marked read so the poller does not rescan them every
  five minutes. ``email_worker.py`` scans SINCE, not UNSEEN, so the messages
  are still picked up.
- Anything touching a removal, correction, legal threat, bug, or attachment is
  logged and escalated; only clean general FAQs and B2B notes can be
  auto-replied, and only with the strict guards in support_triage.classify().
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import logging
import os
import re
import sys
from datetime import datetime, UTC, timedelta
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

import support_triage as st

log = logging.getLogger("support_poller")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCK_PATH = "/tmp/mtblotter_support_triage.lock"
ATTACHMENT_ROOT = os.path.join(BASE_DIR, "support_attachments")

FOLDER_PROCESSING = "INBOX.Support.Processing"
FOLDER_PENDING = "INBOX.Support.Pending"
FOLDER_REPLIED = "INBOX.Support.Replied"
FOLDER_IGNORED = "INBOX.Support.Ignored"

_BLOTTER_CHECKER = None


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _extract_body(msg: Any) -> tuple[str, str]:
    plain: str | None = None
    html: str | None = None
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain" and plain is None:
            payload = part.get_payload(decode=True)
            if payload:
                plain = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        elif ctype == "text/html" and html is None:
            payload = part.get_payload(decode=True)
            if payload:
                raw = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                html = re.sub(r"<script[\s\S]*?</script>", " ", raw, flags=re.I)
                html = re.sub(r"<style[\s\S]*?</style>", " ", html, flags=re.I)
                html = re.sub(r"<[^>]+>", " ", html)
                html = re.sub(r"\s+", " ", html).strip()
    if plain is not None and plain.strip():
        return plain.strip(), "email_plain"
    if html:
        return html, "email_html"
    return "", "none"


def _attachments(msg: Any) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        if not filename:
            continue
        payload = part.get_payload(decode=True) or b""
        found.append(
            {
                "filename": _decode_header(filename),
                "content_type": part.get_content_type(),
                "size": str(len(payload)),
            }
        )
    return found


def _safe_filename(name: str) -> str:
    name = os.path.basename(name or "attachment")
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
    return name or "attachment"


def _save_attachments(msg: Any, message_id: str) -> list[str]:
    """Save attachments to a 0700 directory with 0600 files. Returns paths."""
    paths: list[str] = []
    if not os.path.isdir(ATTACHMENT_ROOT):
        os.makedirs(ATTACHMENT_ROOT, mode=0o700, exist_ok=True)
    try:
        os.chmod(ATTACHMENT_ROOT, 0o700)
    except OSError:
        pass
    tag = re.sub(r"[^A-Za-z0-9_-]", "", message_id or "")[:24] or datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    folder = os.path.join(ATTACHMENT_ROOT, tag)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        if not filename:
            continue
        payload = part.get_payload(decode=True) or b""
        path = os.path.join(folder, _safe_filename(filename))
        with open(path, "wb") as handle:
            handle.write(payload)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        paths.append(path)
    return paths


def _ensure_folder(mail: Any, name: str) -> None:
    try:
        status, data = mail.list(name)
        if status == "OK" and data and any(item for item in data if item):
            return
    except Exception:
        pass
    try:
        status, _ = mail.create(name)
        if status != "OK":
            log.warning("Could not create folder %s: %s", name, status)
    except Exception as exc:
        log.warning("Could not create folder %s: %s", name, exc)


def _move_message(mail: Any, num: bytes, destination: str) -> bool:
    """Copy current mailbox message to destination, delete it, and expunge."""
    try:
        mail.uid("STORE", num, "+FLAGS", "\\Seen")
        status, _ = mail.uid("COPY", num, destination)
        if status != "OK":
            log.warning("COPY to %s failed for %s", destination, num)
            return False
        mail.uid("STORE", num, "+FLAGS", "\\Deleted")
        mail.expunge()
        return True
    except Exception as exc:
        log.warning("Could not move %s to %s: %s", num, destination, exc)
        return False


def _reap_stale_processing(mail: Any, older_than_minutes: int = 15) -> None:
    """Return stuck Processing messages to INBOX so nothing is hidden."""
    try:
        status, _ = mail.select(FOLDER_PROCESSING)
        if status != "OK":
            return
        status, data = mail.uid("SEARCH", None, "ALL")
        if status != "OK" or not data or not data[0]:
            return
        cutoff = datetime.now(UTC) - timedelta(minutes=older_than_minutes)
        for num in data[0].split():
            try:
                status, fetched = mail.uid("FETCH", num, "(INTERNALDATE)")
                if status != "OK":
                    continue
                raw = fetched[0][1] if fetched and isinstance(fetched[0], tuple) else b""
                match = re.search(rb"INTERNALDATE \((.*?)\)", raw)
                if not match:
                    continue
                when = parsedate_to_datetime(_decode_header(match.group(1).decode("utf-8", "replace")))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                if when >= cutoff:
                    continue
                log.warning("Reaping stale processing message %s (date=%s)", num, when.isoformat())
                mail.uid("STORE", num, "-FLAGS", "\\Seen")
                mail.uid("COPY", num, "INBOX")
                mail.uid("STORE", num, "+FLAGS", "\\Deleted")
                mail.expunge()
            except Exception as exc:
                log.warning("Could not reap processing message %s: %s", num, exc)
    except Exception as exc:
        log.warning("Processing reaper failed: %s", exc)


def _blotter_checker():
    global _BLOTTER_CHECKER
    if _BLOTTER_CHECKER is None:
        from email_worker import EmailWorker

        _BLOTTER_CHECKER = EmailWorker()
    return _BLOTTER_CHECKER


def _looks_like_blotter(subject: str, sender: str, body: str, sender_email: str = "") -> bool:
    """Use the ingestion worker's own heuristic when available.

    Our own @mtblotter.com domain contains the word "blotter", which would
    make the ingestion heuristic misclassify every self-mail as a county
    feed. For our own domain, apply the same body/subject markers only.
    """
    if sender_email and sender_email.lower().endswith("@mtblotter.com"):
        text = f"{subject}\n{body}".lower()
        strong = (
            "blotter", "media log", "daily activity", "daily log",
            "calls for service", "call log", "dispatch log", "public report",
            "press release",
        )
        if any(marker in text for marker in strong):
            return True
        weak = ("dispatch", "incident", "arrest", "cad", "police", "sheriff")
        if sum(1 for marker in weak if marker in text) >= 2:
            import re as _re

            if _re.search(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", text):
                return True
        return False

    try:
        checker = _blotter_checker()
        return bool(checker._looks_like_blotter_email(subject, sender, body))
    except Exception as exc:
        log.debug("EmailWorker heuristic unavailable: %s", exc)
        text = f"{subject}\n{body}".lower()
        markers = ("blotter", "media log", "daily log", "calls for service", "roster", "inmate")
        if any(marker in text for marker in markers) and re.search(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", text):
            return True
        return False


def _has_pdf_or_docx(msg: Any) -> bool:
    """True when the message carries at least one .pdf or .docx attachment."""
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        if filename and filename.lower().endswith((".pdf", ".docx")):
            return True
    return False


# Hill County Sheriff's Office (hillso.org) and Havre PD (ci.havre.mt.us)
# publish the jail rosters and media logs that the email worker ingests. Their
# blotters are often attachment-only with an empty body (the DOCX/PDF carries
# the data), so a body-only heuristic misses them and the support poller
# claims them as tickets. Sender domain + attachment is the reliable signal.
COUNTY_BLOTTER_DOMAINS = ("hillso.org", "ci.havre.mt.us")
COUNTY_BLOTTER_MARKERS = (
    "roster",
    "inmate",
    "booking",
    "jail",
    "detention",
    "media log",
    "daily log",
    "calls for service",
    "blotter",
    "media",
)


def _looks_like_county_blotter(
    msg: Any,
    subject: str,
    sender_raw: str,
    sender_email: str = "",
) -> bool:
    """True when a message is a county public-safety blotter/roster.

    These belong to the email worker's ingestion path, not support triage.
    Requires a known county sender, a PDF/DOCX attachment, and a blotter-ish
    subject or sender line. Sensitive matters (removal/correction/legal) are
    handled by the caller via its own category check.
    """
    sender = (sender_email or sender_raw or "").lower()
    if not any(domain in sender for domain in COUNTY_BLOTTER_DOMAINS):
        return False
    if not _has_pdf_or_docx(msg):
        return False
    text = f"{subject}\n{sender_raw}".lower()
    return any(marker in text for marker in COUNTY_BLOTTER_MARKERS)


def _looks_like_roster_attachment(
    msg: Any,
    subject: str,
    sender_raw: str,
) -> bool:
    """True for forwarded rosters from any sender that carry a DOCX roster."""
    text = f"{subject}\n{sender_raw}".lower()
    if not any(
        marker in text
        for marker in ("roster", "inmate", "booking", "jail", "detention")
    ):
        return False
    for part in msg.walk():
        filename = part.get_filename()
        if filename and filename.lower().endswith(".docx"):
            return True
    return False


def _looks_like_threat(subject: str, body: str) -> bool:
    text = f"{subject}\n{body}".lower()
    return any(re.search(rf"\b{re.escape(term)}\b", text) for term in st._THREAT)


def _looks_like_bounce(subject: str, body: str) -> bool:
    text = f"{subject}\n{body}".lower()
    markers = (
        "undelivered mail returned to sender",
        "delivery status notification",
        "mail delivery subsystem",
        "returned to sender",
        "failure notice",
    )
    return any(marker in text for marker in markers)


def _is_site_notification(sender_email: str, subject: str) -> bool:
    sender = (sender_email or "").lower()
    subject_l = (subject or "").lower()
    if sender in {"montanablotter@gmail.com", "support@mtblotter.com"}:
        return True
    return any(
        marker in subject_l
        for marker in ("[montana blotter]", "scheduled job", "job recovered", "pipeline event")
    )


def _summary(category: str, subject: str, sender: str) -> str:
    label = {
        "removal_request": "Removal request",
        "factual_correction": "Factual correction",
        "legal_threat": "Legal threat",
        "b2b_inquiry": "Business inquiry",
        "bug_report": "Bug report",
        "general_faq": "General inquiry",
        "spam_or_abuse": "Spam/abuse",
    }.get(category, category)
    clean_subject = re.sub(r"\s+", " ", subject or "")[:180] or "(no subject)"
    return f"{label}: {clean_subject} — from {sender or 'unknown'}"


def _handle_raw(
    raw: bytes,
    *,
    num: bytes,
    dry_run: bool,
    move: bool,
    mail: Any,
) -> str:
    try:
        msg = message_from_bytes(raw)
    except Exception as exc:
        log.error("Could not parse message %s: %s", num, exc)
        return "parse_failed"

    subject = _decode_header(msg.get("Subject"))
    sender_raw = _decode_header(msg.get("From"))
    sender_email = parseaddr(sender_raw)[1] or sender_raw
    message_id = (msg.get("Message-ID") or "").strip() or (
        "sha256:" + hashlib.sha256(raw).hexdigest()
    )

    # Our own auto-replies must never be re-ingested as new tickets.
    if msg.get("X-MTBLOTTER-AUTOREPPLY"):
        log.info("Skipping outbound auto-reply %s", message_id or num)
        return "skipped_auto_reply"

    existing = st.find_ticket_by_external_id(message_id) if message_id else None
    if existing:
        log.info("Skipping already-logged message %s (ticket %s).", message_id or num, existing.get("id"))
        return "duplicate"

    body, _body_method = _extract_body(msg)
    if _looks_like_bounce(subject, body) or _is_site_notification(sender_email, subject):
        log.info("Skipping bounce/site notification: %r", subject[:120])
        return "skipped_notification"

    attachments = _attachments(msg)
    has_attachments = bool(attachments)

    classification = st.classify(subject, body, has_attachments=has_attachments)
    category = classification["category"]
    urgency = classification["urgency"]

    # County blotters belong to the existing ingestion pipeline, unless the
    # message itself is a removal/correction/legal matter with attachments.
    # Attachment-only rosters (empty body) are detected by sender domain +
    # attachment, because the body-only heuristic misses them.
    sensitive = category in {"removal_request", "factual_correction", "legal_threat"}
    blotter_like = (
        _looks_like_blotter(subject, sender_raw, body, sender_email)
        or _looks_like_county_blotter(msg, subject, sender_raw, sender_email)
        or _looks_like_roster_attachment(msg, subject, sender_raw)
    )
    if blotter_like and not sensitive:
        log.info("Skipping county blotter email for support triage: %r", subject[:120])
        if not dry_run:
            # Leave it in INBOX for email_worker.py (which scans SINCE, not
            # UNSEEN), but stop re-scanning it every 5 minutes.
            with contextlib.suppress(Exception):
                mail.uid("STORE", num, "+FLAGS", "\\Seen")
        return "skipped_blotter"

    entities = st.extract_entities(f"{subject}\n{body}")
    lookup = st.lookup_record(
        name=entities.get("name"),
        county=entities.get("county"),
        booking_id=entities.get("booking_id"),
    )
    draft = st.draft_reply(category, entities)
    ticket_summary = _summary(category, subject, sender_email)

    if dry_run:
        print("=" * 78)
        print(f"DRY RUN  uid={num!r} message_id={message_id!r}")
        print(f"From: {sender_raw}")
        print(f"Subject: {subject}")
        print(f"Attachments: {len(attachments)}")
        print(f"Category: {category} | Urgency: {urgency} | Auto-eligible: {classification['auto_reply_eligible']}")
        print(f"Reason: {classification['reason']}")
        print(f"Entities: {entities}")
        print(f"DB: {lookup['summary']}")
        print(f"Draft ({len(draft.split())} words):")
        print(draft or "(no reply)")
        print("=" * 78)
        return "dry_run"

    attachment_paths: list[str] = []
    if has_attachments:
        try:
            attachment_paths = _save_attachments(msg, message_id)
        except Exception as exc:
            log.error("Could not save attachments for %s: %s", message_id, exc)

    auto_reply_ok = (
        classification["auto_reply_eligible"]
        and not has_attachments
        and os.environ.get("MB_SUPPORT_AUTO_REPLY", "1").strip().lower()
        not in {"0", "false", "no"}
    )

    if (
        category == "spam_or_abuse"
        and urgency == "low"
        and not _looks_like_threat(subject, body)
        and not has_attachments
    ):
        status = "closed_ignored"
    else:
        status = "pending_review"

    ticket_id = st.log_ticket(
        channel="email",
        sender_handle=sender_email or sender_raw,
        category=category,
        urgency=urgency,
        summary=ticket_summary,
        raw_message=body[:20000],
        status=status,
        draft_reply=draft or None,
        matched_record_id=lookup.get("matched_record_id"),
        db_match_summary=lookup.get("summary"),
        has_attachments=has_attachments,
        external_id=message_id or None,
        attachment_paths=",".join(attachment_paths) or None,
    )

    if status == "closed_ignored":
        log.info("Ticket %s logged and closed as ignored spam", ticket_id)
        destination = FOLDER_IGNORED
    elif auto_reply_ok:
        # The ticket is already logged before the send, so an audit row exists
        # even if SMTP succeeds but the follow-up update fails.
        ok, error = st.send_email(sender_email, f"Re: {subject}", draft)
        if ok:
            st.update_ticket(ticket_id, status="auto_replied", resolved_at=st.utcnow())
            status = "auto_replied"
            log.info("Ticket %s auto-replied to %s (%s)", ticket_id, sender_email, category)
            destination = FOLDER_REPLIED
        else:
            log.error("Auto-reply failed for %s: %s; leaving ticket %s pending review", sender_email, error, ticket_id)
            st.update_ticket(ticket_id, status="pending_review")
            destination = FOLDER_PENDING
            posted = st.post_discord(
                {
                    "id": ticket_id,
                    "category": category,
                    "urgency": urgency,
                    "channel": "email",
                    "sender_handle": sender_email or sender_raw,
                    "summary": classification["reason"],
                    "draft_reply": draft,
                    "matched_record_id": lookup.get("matched_record_id"),
                    "db_match_summary": lookup.get("summary"),
                }
            )
            if posted:
                st.update_ticket(ticket_id, discord_notified_at=st.utcnow())
            else:
                log.error("Ticket %s queued but Discord notification failed.", ticket_id)
    else:
        log.warning(
            "Ticket %s pending review: %s / %s / %s",
            ticket_id, category, urgency, classification["reason"],
        )
        destination = FOLDER_PENDING
        posted = st.post_discord(
            {
                "id": ticket_id,
                "category": category,
                "urgency": urgency,
                "channel": "email",
                "sender_handle": sender_email or sender_raw,
                "summary": classification["reason"],
                "draft_reply": draft,
                "matched_record_id": lookup.get("matched_record_id"),
                "db_match_summary": lookup.get("summary"),
            }
        )
        if posted:
            st.update_ticket(ticket_id, discord_notified_at=st.utcnow())
        else:
            log.error("Ticket %s queued but Discord notification failed.", ticket_id)

    if move:
        if not _move_message(mail, num, destination):
            log.error("Ticket %s created but message could not be filed to %s.", ticket_id, destination)
    return status


def run_once(dry_run: bool, limit: int | None, move: bool) -> int:
    st.ensure_support_tickets()
    import imaplib
    import config

    if not config.EMAIL_USER or not config.EMAIL_PASSWORD:
        log.error("Inbound IMAP credentials are not configured.")
        return 2

    mail = imaplib.IMAP4_SSL(
        config.IMAP_SERVER or "mail.dreamhost.com",
        int(config.IMAP_PORT or 993),
        timeout=30,
    )
    try:
        mail.login(config.EMAIL_USER, config.EMAIL_PASSWORD)
        for folder in (FOLDER_PROCESSING, FOLDER_PENDING, FOLDER_REPLIED, FOLDER_IGNORED):
            _ensure_folder(mail, folder)
        _reap_stale_processing(mail)

        mail.select("INBOX")
        status, data = mail.uid("SEARCH", None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            log.info("No unseen support mail.")
            return 0
        nums = sorted(data[0].split(), key=lambda value: int(value), reverse=True)
        if limit:
            nums = nums[: int(limit)]
        log.info("Found %d unseen support message(s).", len(nums))

        # Fetch first, then move one by one. This keeps UIDs valid in INBOX
        # and avoids the failure mode of fetching from a folder after expunge.
        fetched: list[tuple[bytes, bytes]] = []
        for num in nums:
            try:
                status, data = mail.uid("FETCH", num, "(RFC822)")
                if status == "OK" and data and isinstance(data[0], tuple):
                    fetched.append((num, data[0][1]))
            except Exception as exc:
                log.warning("Could not fetch %s: %s", num, exc)

        counts: dict[str, int] = {}
        for num, raw in fetched:
            try:
                outcome = _handle_raw(raw, num=num, dry_run=dry_run, move=move, mail=mail)
            except Exception as exc:
                log.exception("Triage failed for %s: %s", num, exc)
                outcome = "error"
                if move and not dry_run:
                    try:
                        st.log_ticket(
                            channel="email",
                            sender_handle="unknown",
                            category="general_faq",
                            urgency="medium",
                            summary=f"Processing error: {str(exc)[:200]}",
                            raw_message="",
                            status="pending_review",
                        )
                        _move_message(mail, num, FOLDER_PENDING)
                    except Exception as move_exc:
                        log.error("Could not file failed message %s: %s", num, move_exc)
            counts[outcome] = counts.get(outcome, 0) + 1
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    log.info("Run complete: %s", counts)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Classify and print; do not send, log, or move.")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N newest unseen messages.")
    parser.add_argument("--no-move", action="store_true", help="Leave messages in INBOX (testing only).")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    lock_handle = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("Another support triage run is active; exiting.")
        return 0

    try:
        return run_once(dry_run=args.dry_run, limit=args.limit, move=not args.no_move)
    finally:
        lock_handle.close()


if __name__ == "__main__":
    sys.exit(main())