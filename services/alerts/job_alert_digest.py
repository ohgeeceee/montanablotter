#!/usr/bin/env python3
"""One digest email for job transitions that didn't warrant a direct alert.

job_runner records every ok<->failed transition in ``job_alert_events``. When
a transition is persistent enough to email immediately, the event is marked
emailed. Short blips (and any email whose send failed) stay unsent and are
batched into a single digest by this module, so a job that flaps hourly
produces one summary line instead of two emails per run.

Usage::
    python -m services.alerts.job_alert_digest --days 7
    python -m services.alerts.job_alert_digest --dry-run
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[2]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

import config  # noqa: E402
from services.alerts.legacy import (  # noqa: E402
    collect_alert_recipients,
    send_plaintext_email,
)

DEFAULT_DAYS = 7
DEFAULT_LIMIT_JOBS = 30


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        '''
        CREATE TABLE IF NOT EXISTS job_alert_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_name TEXT NOT NULL,
            event TEXT NOT NULL,
            detected_at TEXT NOT NULL,
            emailed_at TEXT,
            note TEXT
        )
        '''
    )


def _format_ts(value: str | None) -> str:
    if not value:
        return "unknown time"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _format_body(rows: list[sqlite3.Row], limit_jobs: int) -> str:
    grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        grouped[row["job_name"]].append(row)

    lines = [
        "These scheduled-job transitions were too short-lived to warrant a separate alert:",
        "",
        "Each one is recorded in the job run history; nothing here means the data is",
        "missing unless the job is still failing.",
        "",
    ]
    if not grouped:
        return "\n".join(lines).strip() + "\n"

    items = sorted(grouped.items())
    suppressed = max(0, len(items) - limit_jobs)
    for job_name, events in items[:limit_jobs]:
        lines.append(f"- {job_name}")
        for event in events[:10]:
            label = "failed" if event["event"] == "failed" else "recovered"
            lines.append(f"    {label} at {_format_ts(event['detected_at'])}")
        if len(events) > 10:
            lines.append(f"    … +{len(events) - 10} more transition(s)")
    if suppressed:
        lines.append(f"- … +{suppressed} more job(s) with unsent transitions")
    lines.append("")
    lines.append(
        f"{len(rows)} transition(s) across {len(grouped)} job(s). "
        f"A persistent failure gets its own email; this digest only covers quick blips."
    )
    return "\n".join(lines).strip() + "\n"


def run(
    *,
    days: int = DEFAULT_DAYS,
    dry_run: bool = False,
    limit_jobs: int = DEFAULT_LIMIT_JOBS,
    db_path: str | None = None,
) -> int:
    conn = _connect(db_path)
    try:
        _ensure_schema(conn)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        rows = conn.execute(
            """
            SELECT * FROM job_alert_events
            WHERE emailed_at IS NULL AND detected_at >= ?
            ORDER BY detected_at, id
            LIMIT 5000
            """,
            (cutoff,),
        ).fetchall()
        if not rows:
            print("No unsent job-alert events.")
            return 0

        body = _format_body(rows, limit_jobs)
        subject = (
            f"[Montana Blotter] Job digest: {len({r['job_name'] for r in rows})} job(s), "
            f"{len(rows)} transition(s)"
        )
        if dry_run:
            print(subject)
            print("-" * len(subject))
            print(body)
            return 0

        recipients = collect_alert_recipients(conn)
        if not recipients:
            print("No alert recipients configured; leaving events unsent.", file=sys.stderr)
            return 1
        if not send_plaintext_email(recipients, subject, body):
            print("Digest email failed to send; leaving events unsent.", file=sys.stderr)
            return 1

        ids = [row["id"] for row in rows]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            conn.execute(
                f"UPDATE job_alert_events SET emailed_at = datetime('now') WHERE id IN ({placeholders})",
                chunk,
            )
        conn.commit()
        print(
            f"Sent digest to {len(recipients)} recipient(s): "
            f"{len(rows)} transition(s) across {len({r['job_name'] for r in rows})} job(s)."
        )
        return 0
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Email one digest of job transitions that didn't trigger a direct alert."
    )
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="Lookback window for unsent events (default: 7).")
    parser.add_argument("--limit-jobs", type=int, default=DEFAULT_LIMIT_JOBS, help="Max jobs to list individually (default: 30).")
    parser.add_argument("--dry-run", action="store_true", help="Print the digest without sending or marking anything.")
    args = parser.parse_args()
    return run(days=args.days, dry_run=args.dry_run, limit_jobs=args.limit_jobs)


if __name__ == "__main__":
    raise SystemExit(main())