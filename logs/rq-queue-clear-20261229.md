# RQ ingestion queue clear + worker restart — verification

**Task:** t_db51f6e2 — Clear stale RQ ingestion queue (1390 duplicate jobs, 0 workers) and restart ingestion
**Operator:** blotter-ops
**Completed:** 2026-12-29 ~14:58 UTC
**Host:** vm2778 (/opt/montanablotter)

## Result: DONE

- `rq:queue:ingestion` cleared from 1390 queued jobs → **0** (parsing/publishing also 0).
- All 1390 retired jobs recorded in `blotter.db:rq_orphaned_jobs` (1390 ingestion rows + 1 related overdue scheduled parse row = 1391; every row has `attachment_existed=0`).
- Supervised workers running for ingestion, parsing, and publishing (systemd user units, `Restart=always`, enabled).
- New test email enqueued and completed end-to-end (ingestion → parse → publish, all FINISHED); no blotter/post created (0-incident test PDF).
- `hermes_mail_health.py`: `[PASS] QUEUE: empty ingestion queue; workers=1`.

## 1. Pre-delete verification (re-check before deleting)

| Check | Result |
|---|---|
| Queue length | 1390 |
| Unique job IDs | 1390 |
| Job statuses | all `queued` |
| Job keys missing | 0 |
| Unique attachment paths | 9 |
| Unique source keys | 6 |
| Jobs whose attachment exists on disk | **0** |
| Created range | 2026-11-17 20:15:08Z → 2026-12-21 06:30:07Z |

Per-path counts: `1117 log.pdf` 313, `1118 log.pdf` 249, `11-19 media log.pdf` 153, `11-16/11-13/11-12/11-11 media.pdf` 141 each, `11-20 log.pdf` 110, `court_order.pdf` 1.

All 8 real emails map to source documents/ingestion jobs already `published` on 2026-11-22 (SD 98, 103, 113, 114–117, 123). `court_order.pdf` is the 193-byte test stub with no DB row; its copies are retained under `uploads/retry/` and `uploads/retry/processed/`.

Full per-job listing: `queue_audit_20261229.json` (job id, status, created_at, function, attachment path, source key, exists_on_disk).

Redis RDB restore point before deletion: `/opt/montanablotter/backups/rq-queue-20261229/dump-20261229.rdb` (1,090,326 bytes, 1403 keys, `redis-check-rdb` OK).

## 2. Retirement

- Deleted `rq:queue:ingestion` and all 1390 `rq:job:*` keys for the queued jobs.
- Created and populated `blotter.db:rq_orphaned_jobs` (1391 rows):
  - 1390 `queued` ingestion rows, each with job id, source key, attachment path, reason, and the already-published source/ingestion job ids.
  - 1 `scheduled` parsing row for job `2be7387f-8123-4786-b178-7bfbba1bb75f` (42-day-overdue parse retry for SD 98, missing attachment), retired before starting the parsing worker.
- Left the already-canceled `1f2d5f8d-1436-48ec-b1da-75ecb75f3c5b` (JAILROSTER.pdf, 2026-12-18) in RQ's `rq:canceled:ingestion` registry; it was never in the ingestion queue.
- Did not delete `uploads/retry/` or `uploads/retry/processed/` (26 files + dir intact).

## 3. Workers (supervised)

Systemd **user** units (user manager, `Linger=yes`, `Restart=always`, `RestartSec=5`), all enabled:

| Unit | Queue | PID | Worker name | Log |
|---|---|---|---|---|
| `montanablotter-rq-ingestion.service` | ingestion | 2476199 | 81410ebc1fa24d1da3adb0142679d78e | `logs/rq-ingestion.log` |
| `montanablotter-rq-parsing.service` | parsing | 2474931 | 9446003d4f5b4e999cc800be5f4c3312 | `logs/rq-parsing.log` |
| `montanablotter-rq-publishing.service` | publishing | 2474932 | 2de2c314733644b5bd07f4b50b95b84e | `logs/rq-publishing.log` |

The ingestion unit uses the exact command from the task:
`/opt/montanablotter/venv/bin/rq worker ingestion --url redis://127.0.0.1:6379/0 -P /opt/montanablotter`

Parsing/publishing were added because `core.tasks.process_incoming_email_item` enqueues `parse_pdf`/`publish_incidents`; without downstream workers a test email would stop after the ingestion stage. (See handoff comment on dev card t_08e42041.)

All three workers are idle with fresh heartbeats (≈14:55–14:56 UTC) and were re-verified after restart. The ingestion worker was restarted once after an initially stale idle heartbeat; the new worker key heartbeats normally.

## 4. End-to-end test

A new test email was appended to `support@mtblotter.com` INBOX (Message-ID `<rq-e2e-1798555288@mtblotter.com>`, subject `RQ ingestion end-to-end test 20261229`, attachment `test_minimal.pdf`, 0 incidents), then the email worker scanned and enqueued it.

| Stage | Job ID | Status | Result |
|---|---|---|---|
| ingestion | `fbc83659-cdf2-4cec-9f46-33c25929248d` | FINISHED | ok, next_job_id=965f905f… |
| parsing | `965f905f-ddc2-45a7-a717-ae466c5309a5` | FINISHED | ok, incident_count=0, next_job_id=9868e1e4… |
| publishing | `9868e1e4-fc2e-4d8c-849c-d4cd5c6c554b` | FINISHED | ok, blotter_id=0, post_count=0 |

- `source_document` 398 (`test_minimal.pdf`) created; `ingestion_job` 374 ended `published`; **no blotter and no records** were created (0 incidents), so no public pollution.
- Test email filed to `INBOX.Notifications`.
- Queue depths after the test: ingestion 0, parsing 0, publishing 0.

Test artifacts left as evidence: SD 398 / job 374, `uploads/test_minimal.pdf`, test email in INBOX.Notifications. The `court_order.pdf` stub remains under `uploads/retry/` and `uploads/retry/processed/`.

## 5. Cron / mail.log

The 15-minute email-worker cron ran at 2026-12-29 14:45:01Z and finished cleanly:

```
job_start ... email_worker.py --mode queue
queued_count=0
[Q queue scan complete: 0 item(s)]
job_finish status=ok exit_code=0
```

Queue depths after that cron run: ingestion 0, parsing 0, publishing 0.

## 6. Health check

`venv/bin/python scripts/ops/hermes_mail_health.py`:

```
[PASS] QUEUE: empty ingestion queue; workers=1
STATUS: INCONCLUSIVE/CONFIG (exit 2)
```

The exit 2 is from an unrelated CONFIG warning about the `job_runner` alert path (silent-failure risk), not the queue. The known `_sample_ids` bytes bug does not affect a depth-0 queue; it remains for non-empty queues (dev card t_08e42041).

## 7. Notes / separate backlog (not touched)

- 10 `idle` DB ingestion jobs from 2026-11-01/02 (Bozeman/Missoula JSON sources) and 2 `failed` Whitefish PDF jobs (65/66, "No public post was created for this blotter") are DB-level backlog outside the RQ queue; they were not part of this task.
- The duplicate-enqueue root cause (same email re-enqueued by the 15-minute scan) is still open on t_08e42041; the 1390 were its symptom.
- Test self-test jobs (`core.queue_helpers.sha256_file`) are in RQ's finished/failed registries from the worker smoke test; harmless and clearly identifiable by function name.

## 8. Verification checklist

- [x] Re-checked all 1390 attachments missing before deletion (0 exist).
- [x] Cleared the stale queue without blind-requeue; registered every retired job in `rq_orphaned_jobs`.
- [x] Redis RDB backup taken before deletion.
- [x] Started supervised ingestion worker (and downstream parsing/publishing workers needed for end-to-end).
- [x] Queue depth 0; worker heartbeats present; cron email worker run clean.
- [x] New test email enqueued and completed end-to-end with no public blotter/post.
- [x] `hermes_mail_health.py` QUEUE PASS (overall exit 2 is an unrelated config warning).