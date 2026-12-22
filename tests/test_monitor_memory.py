"""Tests for scripts/ops/monitor_memory.sh (nginx 502/504 window logic)."""
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ops" / "monitor_memory.sh"


def _ts(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime(
        "%d/%b/%Y:%H:%M:%S"
    )


def _log(path: Path, entries: list[tuple[int, int]]) -> None:
    """entries: (status, minutes_ago) pairs."""
    lines = []
    for status, minutes in entries:
        lines.append(
            f'127.0.0.1 - - [{_ts(minutes)}] "GET /x HTTP/1.1" {status} 0 "-" "test"\n'
        )
    path.write_text("".join(lines))


def _run(tmp_path: Path, access: Path, *, threshold: int = 10):
    log = tmp_path / "monitor.log"
    state = tmp_path / "monitor.state"
    env = dict(
        os.environ,
        MONITOR_LOG=str(log),
        MONITOR_STATE=str(state),
        MONITOR_LOCK=str(tmp_path / "monitor.lock"),
        NGINX_ACCESS_LOG=str(access),
        STATUS504_THRESHOLD=str(threshold),
        # keep the memory checks out of the way; the assertions are about nginx
        WARN_AVAILABLE_MB="0",
        CRIT_AVAILABLE_MB="0",
        ALERT_COOLDOWN_S="0",
    )
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60
    ), log


def test_alerts_on_recent_504s(tmp_path):
    access = tmp_path / "access.log"
    _log(access, [(504, 1)] * 20 + [(504, 120)] * 20 + [(200, 1)] * 5)
    r, log = _run(tmp_path, access)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "nginx504=20" in r.stdout
    assert "CRITICAL nginx 504 count 20" in log.read_text()


def test_ignores_old_504s_and_200s(tmp_path):
    access = tmp_path / "access.log"
    _log(access, [(504, 120)] * 20 + [(200, 1)] * 50)
    r, log = _run(tmp_path, access)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "nginx504=0" in r.stdout
    assert "nginx 504 count" not in log.read_text()