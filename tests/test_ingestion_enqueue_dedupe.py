"""Regression: ingestion enqueue is idempotent per (source_key, attachment_path).

The 2026-11-17..22 backlog held 1390 jobs for 9 attachment paths (110-564
copies each) because the 15-minute scan re-enqueued mail while no worker was
dequeueing. These tests pin the dedupe at the enqueue boundary.
"""

from __future__ import annotations

import pytest
from rq.exceptions import DuplicateJobError

from core.ingestion_enqueue import enqueue_ingestion_item, ingestion_job_id


class FakeQueue:
    """Minimal stand-in for rq.Queue with the same unique-enqueue contract."""

    def __init__(self) -> None:
        self.jobs: dict[str, object] = {}
        self.enqueue_calls: list[str] = []

    def enqueue(self, func, *args, job_id=None, unique=False, **kwargs):
        self.enqueue_calls.append(job_id)
        if unique and job_id in self.jobs:
            raise DuplicateJobError(f"Job with ID '{job_id}' already exists")
        job = type("Job", (), {"id": job_id, "status": "queued"})()
        self.jobs[job_id] = job
        return job

    def fetch_job(self, job_id):
        return self.jobs.get(job_id)


def _item(source_key="<msg-1@example.com>", attachment="/opt/montanablotter/uploads/test.pdf"):
    return {
        "source_type": "email",
        "source_key": source_key,
        "attachment_path": attachment,
        "source_document_id": 1,
        "ingestion_job_id": 1,
    }


@pytest.fixture
def ledger(tmp_path):
    return str(tmp_path / "test.db")


def test_job_id_is_deterministic_and_pair_scoped():
    first = ingestion_job_id("<a@example.com>", "/uploads/a.pdf")
    second = ingestion_job_id("<a@example.com>", "/uploads/a.pdf")
    other_attachment = ingestion_job_id("<a@example.com>", "/uploads/b.pdf")
    other_key = ingestion_job_id("<b@example.com>", "/uploads/a.pdf")

    assert first == second
    assert first != other_attachment
    assert first != other_key
    assert len(first) == len("ing-") + 32


def test_first_enqueue_returns_job_and_records_ledger(ledger):
    queue = FakeQueue()

    job, status = enqueue_ingestion_item(_item(), queue=queue, db_path=ledger)

    assert status == "queued"
    assert job is not None
    assert queue.enqueue_calls == [ingestion_job_id("<msg-1@example.com>", "/opt/montanablotter/uploads/test.pdf")]

    import sqlite3

    with sqlite3.connect(ledger) as conn:
        rows = conn.execute(
            "SELECT source_key, attachment_path, job_id FROM ingestion_enqueue_dedupe"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][2] == job.id


def test_re_enqueue_same_item_does_not_create_duplicate(ledger):
    queue = FakeQueue()

    first, status = enqueue_ingestion_item(_item(), queue=queue, db_path=ledger)
    assert status == "queued"
    assert first is not None

    second, status2 = enqueue_ingestion_item(_item(), queue=queue, db_path=ledger)

    assert second is None
    assert status2.startswith("duplicate:")
    assert len(queue.enqueue_calls) == 1


def test_re_enqueue_after_ledger_loss_still_blocked_by_rq_job_id(ledger):
    """The deterministic RQ id is a backstop when the ledger row is gone."""
    queue = FakeQueue()

    first, status = enqueue_ingestion_item(_item(), queue=queue, db_path=ledger)
    assert status == "queued"

    import os

    os.remove(ledger)  # simulate ledger loss / different DB file

    second, status2 = enqueue_ingestion_item(_item(), queue=queue, db_path=ledger)

    # The ledger was recreated empty, so the RQ unique guard must catch it.
    assert second is None
    assert status2.startswith("duplicate:rq:")
    assert len(queue.jobs) == 1


def test_different_attachment_is_a_distinct_job(ledger):
    queue = FakeQueue()

    first, _ = enqueue_ingestion_item(_item(), queue=queue, db_path=ledger)
    second, status = enqueue_ingestion_item(
        _item(attachment="/opt/montanablotter/uploads/other.pdf"), queue=queue, db_path=ledger
    )

    assert first is not None
    assert status == "queued"
    assert second is not None
    assert second.id != first.id
    assert len(queue.enqueue_calls) == 2


def test_missing_keys_are_rejected(ledger):
    queue = FakeQueue()

    job, status = enqueue_ingestion_item({"source_key": "", "attachment_path": "/x.pdf"}, queue=queue, db_path=ledger)

    assert job is None
    assert status == "error:missing_source_key_or_attachment"
    assert queue.enqueue_calls == []


def test_enqueue_mode_dedupes_across_scans(monkeypatch, ledger):
    """The cron path (email_worker --mode queue) must not duplicate a rescan."""
    import contextlib

    import email_worker as ew
    import core.ingestion_enqueue as ie

    items = [_item()]

    class FakeWorker:
        last_havre_roster_published_count = 0
        last_scan_failed_accounts = []

        def scan_mailbox_for_new_items(self):
            return items

    @contextlib.contextmanager
    def fake_lock(*args, **kwargs):
        yield True

    monkeypatch.setattr(ew, "EmailWorker", FakeWorker)
    monkeypatch.setattr(ew, "redis_lock", fake_lock)
    monkeypatch.setattr(ie, "ingestion_q", FakeQueue())
    monkeypatch.setattr(ie, "_default_db_path", lambda: ledger)

    assert ew.enqueue_mode() == (1, [])
    # Second scan (same email still visible) is a duplicate skip, not a new job.
    assert ew.enqueue_mode() == (0, [])
    assert len(ie.ingestion_q.jobs) == 1