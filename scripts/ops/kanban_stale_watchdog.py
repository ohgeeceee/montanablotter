#!/usr/bin/env python3
"""
kanban_stale_watchdog.py — reclaim kanban cards that stopped heartbeating.

The gateway dispatcher logs "stuck" when a worker dies but does not reclaim
it. This watchdog runs from cron every 5 minutes, finds cards in `running`
state whose newest heartbeat is older than KANBAN_STALE_MIN (default 20 min),
and reclaims them so the dispatcher can move on instead of stalling the queue.

Set KANBAN_STALE_MIN high (e.g. 100000) for a dry run that only reports ages.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERMES = Path(os.getenv("HERMES_BIN", "/home/ubuntu/.local/bin/hermes"))
STALE_MIN = int(os.getenv("KANBAN_STALE_MIN", "20"))
LOG = Path(os.getenv("KANBAN_WATCHDOG_LOG", "/opt/montanablotter/logs/kanban_watchdog.log"))
HEARTBEAT_RE = re.compile(
    r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)\] \[run \d+\] heartbeat"
)


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}"
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def run(args: list[str], timeout: int = 20) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def running_tasks() -> list[str]:
    out = run([str(HERMES), "kanban", "list"])
    if out is None:
        log("kanban list timed out")
        return []
    if out.returncode != 0:
        log(f"kanban list failed: {out.stderr.strip()[:300]}")
        return []
    ids: list[str] = []
    for line in out.stdout.splitlines():
        # `hermes kanban list` marks running cards with a leading ●
        if line.startswith("●"):
            parts = line.split()
            if len(parts) > 1:
                ids.append(parts[1])
    return ids


def last_heartbeat(task_id: str) -> datetime | None:
    out = run([str(HERMES), "kanban", "show", task_id])
    if out is None:
        return None
    if out.returncode != 0:
        return None
    beats = HEARTBEAT_RE.findall(out.stdout)
    if not beats:
        return None
    raw = beats[-1]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def main() -> int:
    now = datetime.now(timezone.utc)
    reclaimed = 0
    for tid in running_tasks():
        last = last_heartbeat(tid)
        if last is None:
            log(f"{tid}: no heartbeat event found; leaving to dispatcher")
            continue
        age_min = (now - last).total_seconds() / 60
        if age_min >= STALE_MIN:
            log(f"{tid}: stale ({age_min:.0f}m since heartbeat); reclaiming")
            r = run([str(HERMES), "kanban", "reclaim", tid])
            if r is None:
                log(f"{tid}: reclaim timed out")
                continue
            if r.returncode == 0:
                reclaimed += 1
            else:
                log(f"{tid}: reclaim failed: {r.stderr.strip()[:300]}")
        else:
            log(f"{tid}: ok ({age_min:.0f}m since heartbeat)")
    log(f"done — {reclaimed} reclaimed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())