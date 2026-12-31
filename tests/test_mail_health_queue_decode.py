"""Regression: mail health must decode Redis byte strings before job lookups.

``_sample_ids`` was annotated ``list[str]`` but ``lrange`` returns ``bytes``
when the Redis connection uses ``decode_responses=False``. ``check_queue``
then built ``rq:job:b'<id>'`` keys, reported ``sampled_job_records=0/50`` and
labelled a healthy queue "orphaned/stale". These tests pin both the sampler
and the full queue check against a real queued job on a scratch Redis DB.
"""

from __future__ import annotations

import uuid

import pytest

redis = pytest.importorskip("redis")
rq = pytest.importorskip("rq")


def test_sample_ids_decodes_bytes():
    from scripts.ops.hermes_mail_health import _sample_ids

    ids = [b"job-1", b"job-2", b"job-3", b"job-4"]
    sampled = _sample_ids(ids, 3)
    assert all(isinstance(job_id, str) for job_id in sampled)
    assert set(sampled) <= {"job-1", "job-2", "job-3", "job-4"}
    assert "job-1" in sampled and "job-4" in sampled  # first and last always kept


def test_sample_ids_accepts_str_and_bytes_mixed():
    from scripts.ops.hermes_mail_health import _sample_ids

    sampled = _sample_ids(["job-1", b"job-2"], 2)
    assert sampled == ["job-1", "job-2"]


@pytest.mark.parametrize("decode_responses", [False, True], ids=["bytes-client", "str-client"])
def test_check_queue_counts_job_records(decode_responses, monkeypatch):
    """End-to-end: a real queued job must show sampled_job_records > 0.

    Uses Redis DB 15 so production DB 0 is untouched, and a queue named
    ``ingestion`` so ``check_queue`` sees it. Both connection styles are
    covered: ``decode_responses=False`` returns bytes ids (the reported bug),
    while ``decode_responses=True`` returns str ids but raises on
    ``HGETALL`` because RQ job payloads are binary pickle.
    """
    client = redis.Redis(
        host="127.0.0.1", port=6379, db=15, decode_responses=decode_responses
    )
    try:
        client.ping()
    except Exception:  # noqa: BLE001
        pytest.skip("Redis not available on 127.0.0.1:6379/15")

    from rq import Queue

    import core.queue_config as queue_config
    import scripts.ops.hermes_mail_health as health

    queue = Queue("ingestion", connection=client, default_timeout=60)
    job_id = f"test-health-{uuid.uuid4().hex}"
    job = queue.enqueue("time.time", job_id=job_id)
    fake_worker = type("Worker", (), {"name": "test-worker"})()

    monkeypatch.setattr(queue_config, "ingestion_q", queue)
    monkeypatch.setattr(rq.Worker, "all", classmethod(lambda cls, queue: [fake_worker]))

    try:
        result = health.check_queue()
    finally:
        client.delete(f"rq:job:{job_id}", "rq:queue:ingestion")

    assert result.key == "QUEUE"
    assert result.status == "PASS", result.detail
    assert "sampled_job_records=1/1" in result.detail, result.detail
    assert "orphaned" not in result.detail.lower(), result.detail


@pytest.mark.parametrize("decode_responses", [False, True], ids=["bytes-client", "str-client"])
def test_check_queue_orphan_note_only_when_records_missing(decode_responses, monkeypatch):
    """A queue whose job hashes are genuinely gone should still be flagged."""
    client = redis.Redis(
        host="127.0.0.1", port=6379, db=15, decode_responses=decode_responses
    )
    try:
        client.ping()
    except Exception:  # noqa: BLE001
        pytest.skip("Redis not available on 127.0.0.1:6379/15")

    from rq import Queue

    import core.queue_config as queue_config
    import scripts.ops.hermes_mail_health as health

    queue = Queue("ingestion", connection=client, default_timeout=60)
    # Put a stale id in the queue with no job hash (what a real orphan looks like).
    client.lpush("rq:queue:ingestion", "missing-job-id")
    fake_worker = type("Worker", (), {"name": "test-worker"})()

    monkeypatch.setattr(queue_config, "ingestion_q", queue)
    monkeypatch.setattr(rq.Worker, "all", classmethod(lambda cls, queue: [fake_worker]))

    try:
        result = health.check_queue()
    finally:
        client.delete("rq:queue:ingestion")

    assert result.status == "FAIL"
    assert "orphaned/stale" in result.detail
    assert "sampled_job_records=0/1" in result.detail


def _run_main(monkeypatch, check_result, argv_extra):
    import sys

    import scripts.ops.hermes_mail_health as health

    sent = []
    monkeypatch.setattr(
        health,
        "_send_plain",
        lambda recipients, subject, body: (
            sent.append((recipients, subject))
            or health.Result("ALERT", "PASS", "sent")
        ),
    )
    monkeypatch.setattr(health, "check_queue", lambda: check_result)
    monkeypatch.setattr(sys, "argv", ["hermes_mail_health.py", "--only", "queue", *argv_extra])
    code = health.main()
    return code, sent


def test_alert_fires_on_critical_queue_failure(monkeypatch):
    code, sent = _run_main(
        monkeypatch,
        health_result_fail(),
        ["--alert-on-problem"],
    )
    assert len(sent) == 1
    assert sent[0][0]  # recipients captured
    assert code == 1


def test_alert_fires_on_warning(monkeypatch):
    """The queue watchdog alerts on WARN too (worker down with an idle queue)."""
    code, sent = _run_main(
        monkeypatch,
        health_result_warn(),
        ["--alert-on-problem"],
    )
    assert len(sent) == 1
    assert code == 0


def test_alert_does_not_fire_when_healthy(monkeypatch):
    code, sent = _run_main(
        monkeypatch,
        health_result_pass(),
        ["--alert-on-problem"],
    )
    assert sent == []
    assert code == 0


def test_alert_fires_on_inconclusive_queue(monkeypatch):
    """Redis/RQ unavailable should page too, not just an empty queue."""
    import scripts.ops.hermes_mail_health as health

    code, sent = _run_main(
        monkeypatch,
        health.Result("QUEUE", "INCONCLUSIVE", "RQ query failed: ConnectionError"),
        ["--alert-on-problem"],
    )
    assert len(sent) == 1
    assert code == 2


def test_empty_queue_without_workers_warns(monkeypatch):

    import core.queue_config as queue_config
    import scripts.ops.hermes_mail_health as health

    class FakeQueue:
        name = "ingestion"
        connection = redis.Redis(
            host="127.0.0.1", port=6379, db=15, decode_responses=False
        )

        def __len__(self):
            return 0

    monkeypatch.setattr(queue_config, "ingestion_q", FakeQueue())
    monkeypatch.setattr(rq.Worker, "all", classmethod(lambda cls, queue: []))

    result = health.check_queue()
    assert result.status == "WARN"
    assert "workers=0" in result.detail


def health_result_fail():
    import scripts.ops.hermes_mail_health as health

    return health.Result("QUEUE", "FAIL", "depth=3 workers=0", critical=True, action="start worker")


def health_result_warn():
    import scripts.ops.hermes_mail_health as health

    return health.Result("QUEUE", "WARN", "depth=2 workers=1 oldest_job=45m ago")


def health_result_pass():
    import scripts.ops.hermes_mail_health as health

    return health.Result("QUEUE", "PASS", "empty ingestion queue; workers=1")