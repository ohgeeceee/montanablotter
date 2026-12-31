"""Idempotent enqueue for the ingestion RQ queue.

Background
----------
The 15-minute email scan re-reads INBOX mail. When the RQ worker was down (or
a job could not be dequeued) the same attachment was enqueued again and again:
the 2026-11-17..22 backlog held 1390 jobs across only 9 attachment paths and
6 source keys, with 110-564 jobs per path.

Enqueueing is now keyed on ``(source_key, attachment_path)`` in two ways:

1. A durable SQLite ledger (``ingestion_enqueue_dedupe``) records the job id
   for every pair that has been enqueued. It survives Redis flushes/TTLs, so a
   re-scan cannot queue a second job even hours later.
2. The RQ job id is a deterministic hash of the same pair and the enqueue uses
   RQ's atomic ``unique=True`` guard, so two concurrent scans cannot both
   enqueue and a missing ledger row cannot create a duplicate.

A re-enqueue returns ``(None, "duplicate:...")`` instead of enqueueing; the
caller logs it and continues. If a job genuinely needs to be redone after a
permanent failure, delete its RQ job (``rq job``/retry) or the ledger row — the
job's own ``Retry`` policy already covers transient failures.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from rq import Retry
from rq.exceptions import DuplicateJobError

from core.queue_config import ingestion_q

TASK = "core.tasks.process_incoming_email_item"
JOB_TIMEOUT = 15 * 60
RETRY_MAX = 5
RETRY_INTERVAL = (30, 120, 300, 900, 1800)
RESULT_TTL = 24 * 60 * 60
FAILURE_TTL = 14 * 24 * 60 * 60

DEDUPE_TABLE = "ingestion_enqueue_dedupe"

log = logging.getLogger(__name__)


def _default_db_path() -> str:
    try:
        import config  # noqa: PLC0415  (sets DB_PATH from MB_DB_PATH/.env)

        return config.DB_PATH
    except Exception:  # pragma: no cover - config is always present in the app
        return os.getenv(
            "MB_DB_PATH",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "blotter.db"),
        )


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_dedupe_table(db_path: str | None = None) -> None:
    """Create the dedupe ledger if it does not exist yet."""
    with closing(_connect(db_path or _default_db_path())) as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {DEDUPE_TABLE} (
                source_key TEXT NOT NULL,
                attachment_path TEXT NOT NULL,
                job_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (source_key, attachment_path)
            )
            """
        )
        conn.commit()


def ingestion_job_id(source_key: str, attachment_path: str) -> str:
    """Deterministic RQ job id for one (source_key, attachment_path) pair."""
    digest = hashlib.sha256(
        f"{source_key}\x00{attachment_path}".encode("utf-8")
    ).hexdigest()
    return f"ing-{digest[:32]}"


def enqueue_ingestion_item(
    item: dict[str, Any],
    *,
    queue=None,
    retry: Retry | None = None,
    db_path: str | None = None,
) -> tuple[Any, str]:
    """Enqueue one ingestion item at most once per (source_key, attachment_path).

    Returns ``(job, "queued")`` when a new job was enqueued and
    ``(None, "duplicate:<reason>")`` when this exact pair is already queued,
    running, or finished. Unexpected failures return
    ``(None, "error:<ExceptionType>")`` so callers can log/alert them.

    The dedupe key intentionally excludes any source_document_id/ingestion_job_id
    carried in the item: those are derived from the attachment and would defeat
    the purpose if a rescan produced fresh ids.
    """
    source_key = item.get("source_key")
    attachment_path = item.get("attachment_path")
    if not source_key or not attachment_path:
        return None, "error:missing_source_key_or_attachment"

    from rq.job import Job  # noqa: PLC0415  (kept local: rq import cost)

    queue = queue if queue is not None else ingestion_q
    job_id = ingestion_job_id(source_key, attachment_path)
    ledger_path = db_path or _default_db_path()

    # Fast path: ledger says this pair was already queued.
    try:
        ensure_dedupe_table(ledger_path)
        with closing(_connect(ledger_path)) as conn:
            row = conn.execute(
                f"SELECT job_id FROM {DEDUPE_TABLE} "
                "WHERE source_key = ? AND attachment_path = ?",
                (source_key, attachment_path),
            ).fetchone()
            if row is not None:
                return None, f"duplicate:ledger:{row['job_id']}"
    except sqlite3.Error as exc:
        # Never block ingestion because the ledger is unreadable; the RQ job id
        # backstop still prevents a duplicate enqueue.
        log.warning("Dedupe ledger read failed (%s); relying on RQ job id", exc)

    try:
        job = queue.enqueue(
            TASK,
            item,
            job_id=job_id,
            unique=True,
            job_timeout=JOB_TIMEOUT,
            retry=retry
            or Retry(max=RETRY_MAX, interval=list(RETRY_INTERVAL)),
            result_ttl=RESULT_TTL,
            failure_ttl=FAILURE_TTL,
        )
    except DuplicateJobError:
        # The job id already exists in Redis (ledger lost, or a concurrent
        # scan won the race). Treat it as a duplicate, not a failure.
        try:
            fetch = getattr(queue, "fetch_job", None)
            if callable(fetch):
                existing = fetch(job_id)
            else:
                existing = Job.fetch(job_id, connection=queue.connection)
            status = existing.status if existing is not None else "unknown"
        except Exception:  # noqa: BLE001 - status is best-effort logging
            status = "unknown"
        log.warning(
            "Skipping duplicate ingestion enqueue: source_key=%s attachment=%s job=%s status=%s",
            source_key,
            attachment_path,
            job_id,
            status,
        )
        return None, f"duplicate:rq:{status}"
    except Exception as exc:  # noqa: BLE001
        log.error(
            "Failed to enqueue ingestion job source_key=%s attachment=%s: %s",
            source_key,
            attachment_path,
            exc,
        )
        return None, f"error:{type(exc).__name__}"

    try:
        with closing(_connect(ledger_path)) as conn:
            conn.execute(
                f"INSERT OR IGNORE INTO {DEDUPE_TABLE} "
                "(source_key, attachment_path, job_id, created_at) VALUES (?, ?, ?, ?)",
                (source_key, attachment_path, job.id, datetime.now(UTC).isoformat()),
            )
            conn.commit()
    except sqlite3.Error as exc:
        # The RQ job id still prevents an immediate duplicate; the ledger is
        # an additional durability layer, not a hard dependency.
        log.warning("Could not write dedupe ledger row for job %s: %s", job.id, exc)

    return job, "queued"