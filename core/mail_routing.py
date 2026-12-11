"""Outcome-based filing for the inbound records mailbox.

The IMAP worker used to dump every message it touched into a single
``INBOX.Processed`` folder: ingested jail rosters, the site's own cron
alerts, bounce notices from MAILER-DAEMON and vendor spam all ended up in
the same pile. That made the folder useless for finding an agency email
and hid the fact that an agency document had failed.

This module decides *where* a message belongs, from the outcome of
ingestion plus the message itself:

    ingested      -> INBOX.Processed            (rows written to blotter.db)
    queued        -> INBOX.Processed.Pending    (handed to the async queue)
    review        -> INBOX.Processed.Review     (looked ingestable, wasn't)
    unrelated     -> INBOX.Processed.Unrelated  (spam / vendor / no content)
    bounced       -> INBOX.Processed.Bounced    (MAILER-DAEMON, NDRs)
    notification  -> INBOX.Notifications        (the site's own alerts)

Bounce and notification detection wins over the ingest outcome: a bounce
notice never "ingests", so it must not be filed as processed even when the
worker consumed it on the skip path.

Folder names are configurable (``MB_MAIL_FOLDER_*``) and default to
subfolders of ``config.PROCESSED_FOLDER`` so the "left the inbox" pile stays
together, with app notifications kept out of it.
"""

from __future__ import annotations

import re
from email.utils import parseaddr

import config

KINDS = ("ingested", "queued", "review", "unrelated", "bounced", "notification")

LABELS = {
    "ingested": "Ingested into blotter.db",
    "queued": "Queued for ingest (not in DB yet)",
    "review": "Needs review",
    "unrelated": "Unrelated / no records content",
    "bounced": "Delivery failure (bounce)",
    "notification": "Site notification (self-sent)",
}

# Attachments that can carry blotter or roster content.
DOCUMENT_EXTENSIONS = (
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".csv",
    ".jpg",
    ".jpeg",
    ".png",
    ".tif",
    ".tiff",
)

# Subjects/body markers of a police blotter or jail roster.
RECORDS_MARKERS = (
    "blotter",
    "roster",
    "jail",
    "inmate",
    "booking",
    "media log",
    "daily log",
    "call log",
    "dispatch log",
    "activity report",
    "public report",
    "calls for service",
)

# Correspondence *about* the records: a member of the public asking for a
# correction or a records request is mail a human must read — it is not spam,
# even though it carries no attachment and comes from a personal address.
CONCERN_MARKERS = (
    "correction request",
    "corrections request",
    "removal request",
    "record removal",
    "records request",
    "public records request",
    "open records",
    "foia",
    "expunge",
    "remove my",
    "privacy request",
    "data request",
)

BOUNCE_SUBJECT_MARKERS = (
    "delivery status notification",
    "undeliverable",
    "returned mail",
    "mail delivery failed",
    "failure notice",
    "delivery has failed",
)

_PUBLIC_SAFETY_DOMAIN_MARKERS = (
    ".gov",
    "county",
    "sheriff",
    "police",
    "cityof",
    "ci.",
)

SELF_MARKER = "site notification"


def _cfg(name: str, default: str) -> str:
    value = getattr(config, name, None)
    return value if (value or "").strip() else default


def folder_names() -> dict[str, str]:
    """Destination folder for every kind, in creation order."""
    processed = _cfg("PROCESSED_FOLDER", "INBOX.Processed")
    return {
        "ingested": _cfg("MAIL_FOLDER_INGESTED", processed),
        "queued": _cfg("MAIL_FOLDER_QUEUED", f"{processed}.Pending"),
        "review": _cfg("MAIL_FOLDER_REVIEW", f"{processed}.Review"),
        "unrelated": _cfg("MAIL_FOLDER_UNRELATED", f"{processed}.Unrelated"),
        "bounced": _cfg("MAIL_FOLDER_BOUNCED", f"{processed}.Bounced"),
        "notification": _cfg("MAIL_FOLDER_NOTIFICATIONS", "INBOX.Notifications"),
    }


def folder_for(kind: str) -> str:
    names = folder_names()
    return names.get(kind) or names["review"]


def own_addresses() -> set[str]:
    """Mailbox addresses that belong to the site itself."""
    out = set()
    for key in ("EMAIL_USER", "SMTP_USER", "ROSTER_SMTP_USER"):
        value = (getattr(config, key, "") or "").strip().lower()
        if value:
            out.add(value)
    return out


def own_domains() -> set[str]:
    domains = set()
    for address in own_addresses():
        if "@" in address:
            domains.add(address.rsplit("@", 1)[1])
    # The public site's own domain is always "us", even when mail is sent
    # from a different mailbox than the one being polled.
    domains.add("mtblotter.com")
    return domains


def from_address(msg) -> str:
    raw = ""
    if msg is not None:
        raw = (msg.get("From") or "")
    return parseaddr(raw)[1].strip().lower()


def _sender_domain(sender: str) -> str:
    match = re.search(r"[\w.+-]+@([\w.-]+)", sender or "", re.I)
    return match.group(1).lower() if match else ""


def attachment_names(msg) -> list[str]:
    names = []
    if msg is None:
        return names
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        disposition = (part.get_content_disposition() or "").lower()
        if filename or disposition == "attachment":
            names.append(filename or "(unnamed)")
    return names


def has_document_attachment(msg) -> bool:
    return any(
        name.lower().endswith(DOCUMENT_EXTENSIONS)
        for name in attachment_names(msg)
        if name
    )


def is_bounce(msg=None, *, sender: str = "", subject: str = "") -> bool:
    sender = (sender or (msg.get("From") if msg is not None else "") or "").lower()
    subject = (subject or (msg.get("Subject") if msg is not None else "") or "").lower()
    if "mailer-daemon" in sender or "postmaster" in sender:
        return True
    return any(marker in subject for marker in BOUNCE_SUBJECT_MARKERS)


def is_self_notification(msg=None, *, sender: str = "", subject: str = "") -> bool:
    raw_sender = sender or (msg.get("From") if msg is not None else "") or ""
    subject = subject or (msg.get("Subject") if msg is not None else "") or ""

    address = parseaddr(raw_sender)[1].strip().lower()
    if address and address in own_addresses():
        return True
    domain = _sender_domain(address or raw_sender)
    if domain and domain in own_domains():
        return True
    # Cron alerts are prefixed with the site name even when relayed by a
    # different address (e.g. an alert forwarded from the admin mailbox).
    return subject.strip().lower().startswith("[montana blotter]")


def looks_like_records_mail(msg=None, *, sender: str = "", subject: str = "") -> bool:
    sender = sender or (msg.get("From") if msg is not None else "") or ""
    subject = subject or (msg.get("Subject") if msg is not None else "") or ""
    domain = _sender_domain(sender)
    if domain and any(marker in domain for marker in _PUBLIC_SAFETY_DOMAIN_MARKERS):
        return True
    text = subject.lower()
    if any(marker in text for marker in CONCERN_MARKERS):
        return True
    return any(marker in text for marker in RECORDS_MARKERS)


def classify(
    msg,
    *,
    outcome: str | None = None,
    db_status: str | None = None,
    subject: str = "",
    sender: str = "",
) -> str:
    """Return the filing kind for a message.

    ``outcome`` is what the ingest path just did with the message:
    ``ingested`` (rows written), ``queued`` (async job accepted), ``failed``
    (attachment(s) present but nothing ingested), ``unrelated`` (explicitly
    skipped as non-records content) or ``None`` when the caller does not know
    (historical mail being reorganised).

    ``db_status`` is an optional ``ingestion_jobs.status`` looked up by
    Message-ID, used when re-filing old mail.
    """
    if outcome in ("bounced", "notification"):
        # Callers that skip a message for a known reason state it outright.
        return outcome
    if is_bounce(msg, sender=sender, subject=subject):
        return "bounced"
    if is_self_notification(msg, sender=sender, subject=subject):
        return "notification"

    if outcome == "failed":
        return "review"
    if outcome in ("ingested", "queued"):
        return outcome
    if outcome == "unrelated":
        return "review" if looks_like_records_mail(msg, sender=sender, subject=subject) else "unrelated"
    if outcome is not None:
        raise ValueError(f"unknown filing outcome: {outcome!r}")

    # Outcome unknown: decide from the database, then from the message shape.
    status = (db_status or "").strip().lower()
    if status == "published":
        return "ingested"
    if db_status:
        # failed / idle / extracted / retrying — someone handed it to the
        # pipeline but it never published.
        return "review"
    if has_document_attachment(msg):
        return "ingested"
    if looks_like_records_mail(msg, subject=subject, sender=sender):
        return "review"
    return "unrelated"


def label(kind: str) -> str:
    return LABELS.get(kind, kind)


def ensure_folders(mail) -> list[str]:
    """Create every destination folder (idempotent), return the failures."""
    failed = []
    for kind, name in folder_names().items():
        try:
            mail.create(imap_name(name))
        except Exception:
            # CREATE on an existing mailbox returns NO — expected, not a bug.
            pass
    return failed


def imap_name(name: str) -> str:
    """Quote a mailbox name only when it needs quoting.

    imaplib sends the argument as-is, so ``INBOX.Processed`` works bare while
    a custom folder with spaces must be quoted. Keeping the common case bare
    also keeps logs and tests readable.
    """
    name = (name or "").strip()
    if re.fullmatch(r"[A-Za-z0-9._-]+", name):
        return name
    return '"' + name.replace('"', '\\"') + '"'
