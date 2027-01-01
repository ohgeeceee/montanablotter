"""Tests for the /tmp threshold alert in scripts/ops/monitor_memory.sh.

Runs the real monitor with a fake `df` (so /tmp reports a chosen usage) and a
stub notifier, and asserts: CRITICAL at >=90% + email, WARNING at >=80%, no
alert below 80%, and the cooldown preventing duplicate mails.
"""
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ops" / "monitor_memory.sh"


def _setup(tmp_path: Path, pct: int):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    df = bindir / "df"
    df.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "-Pk" ] && [ "$2" = "/tmp" ]; then\n'
        "  echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
        f"  echo 'tmpfs 4161089536 3800000000 361089536 {pct}% /tmp'\n"
        "  exit 0\n"
        "fi\n"
        "exec /bin/df \"$@\"\n"
    )
    df.chmod(0o755)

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
        # this test box is under memory/swap pressure; neutralise those checks
        # so only the /tmp threshold decides the level
        WARN_AVAILABLE_MB="100",
        CRIT_AVAILABLE_MB="50",
        WARN_SWAP_MB="100000",
        TMP_WARN_PCT="80",
        TMP_CRIT_PCT="90",
    )
    return env, notify_log


def _run(tmp_path: Path, pct: int):
    env, notify_log = _setup(tmp_path, pct)
    r = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=120
    )
    calls = notify_log.read_text().splitlines() if notify_log.exists() else []
    return r, calls


def test_critical_at_90_percent_alerts(tmp_path):
    r, calls = _run(tmp_path, 91)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "CRITICAL /tmp is 91% full" in (tmp_path / "monitor.log").read_text()
    assert len(calls) == 1, calls
    assert "CRITICAL" in calls[0]
    assert "/tmp is 91% full" in calls[0]


def test_warning_at_80_percent_alerts(tmp_path):
    r, calls = _run(tmp_path, 85)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "WARNING /tmp is 85% full" in (tmp_path / "monitor.log").read_text()
    assert len(calls) == 1, calls
    assert "WARNING" in calls[0]


def test_no_alert_below_80_percent(tmp_path):
    r, calls = _run(tmp_path, 79)
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls == [], calls
    log = (tmp_path / "monitor.log").read_text()
    assert "tmp_usage" not in log


def test_cooldown_prevents_duplicate_alert(tmp_path):
    r1, calls1 = _run(tmp_path, 91)
    assert r1.returncode == 2
    assert len(calls1) == 1
    r2, calls2 = _run(tmp_path, 91)
    assert r2.returncode == 2
    assert len(calls2) == 1, "second alert within cooldown must not re-notify"