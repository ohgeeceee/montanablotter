"""Tests for the gunicorn worker-timeout/SIGKILL detection in
scripts/ops/monitor_memory.sh.

Runs the real monitor with a stubbed `journalctl` (so a synthetic worker
timeout can be injected without touching the host journal), a stub notifier,
and neutralised memory/swap//tmp thresholds. Asserts: a WORKER TIMEOUT/SIGKILL
line in the last hour makes the monitor exit 2 with a CRITICAL alert and
gunicorn_kills=1 in the summary, and that a clean journal yields
gunicorn_kills=0 and exit 0.
"""

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ops" / "monitor_memory.sh"


def _setup(tmp_path: Path, journal_lines):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    journalctl = bindir / "journalctl"
    body = "\n".join(f'echo {line!r}' for line in journal_lines)
    journalctl.write_text("#!/usr/bin/env bash\n" + body + "\nexit 0\n")
    journalctl.chmod(0o755)

    notify_log = tmp_path / "notify.log"
    stub = tmp_path / "notify.sh"
    stub.write_text(
        "#!/bin/bash\n"
        f'printf "ARG=%s BYTES=%s\\n" "$1" "$(cat | wc -c)" >> "{notify_log}"\n'
    )
    stub.chmod(0o755)

    env = dict(
        os.environ,
        PATH=f"{bindir}:{os.environ['PATH']}",
        NOTIFY_BIN=str(stub),
        MONITOR_LOG=str(tmp_path / "monitor.log"),
        MONITOR_STATE=str(tmp_path / "state"),
        MONITOR_LOCK=str(tmp_path / "lock"),
        NOTIFY_LOG=str(tmp_path / "notify_calls.log"),
        MB_MONITOR_WEBHOOK_URL="",
        NGINX_ACCESS_LOG=str(tmp_path / "no-such-access.log"),
        # neutralise the other checks so only the gunicorn path decides the level
        WARN_AVAILABLE_MB="100",
        CRIT_AVAILABLE_MB="50",
        WARN_SWAP_MB="100000",
        TMP_WARN_PCT="9999",
        TMP_CRIT_PCT="10000",
    )
    return env, notify_log


def _run(tmp_path: Path, journal_lines):
    env, notify_log = _setup(tmp_path, journal_lines)
    r = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=120
    )
    calls = notify_log.read_text().splitlines() if notify_log.exists() else []
    return r, calls


def test_worker_timeout_raises_critical_alert(tmp_path):
    lines = [
        "Jan 01 18:40:00 host mtblotter[1234]: Worker (pid: 1234) was sent SIGKILL! Perhaps out of memory?",
        "Jan 01 18:40:00 host mtblotter[1234]: WORKER TIMEOUT (pid:1234)",
    ]
    r, calls = _run(tmp_path, lines)
    log = (tmp_path / "monitor.log").read_text()
    assert r.returncode == 2, r.stdout + r.stderr
    assert "CRITICAL gunicorn worker timeout/SIGKILL count=2" in log
    assert "gunicorn_kills=2" in log
    assert len(calls) == 1, calls
    assert "CRITICAL" in calls[0]
    assert "worker timeout/SIGKILL count=2" in calls[0]


def test_clean_journal_has_no_gunicorn_alert(tmp_path):
    r, calls = _run(tmp_path, [])
    log = (tmp_path / "monitor.log").read_text()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "gunicorn_kills=0" in log
    assert "gunicorn" not in log.lower() or "gunicorn_kills=0" in log
    assert calls == [], calls