"""Tests for scripts/ops/tmp_cleanup_root.sh.

Covers the safety contract: age threshold, profile-only patterns, fresh profiles
kept, live sessions (SingletonLock) kept, profiles with open files kept, dry run,
browser-running skip, symlink/non-profile non-deletion, unreadable-root skip, and
the regression that the old script skipped itself because its path contained
"playwright".
"""
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ops" / "tmp_cleanup_root.sh"


@pytest.fixture(autouse=True)
def _no_stray_test_browsers():
    """Kill fake 'chromium' copies left by an interrupted earlier run, so the
    browser-running guard cannot make an unrelated test skip."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            exe = (entry / "exe").resolve()
        except OSError:
            continue
        if str(exe).startswith("/tmp/pytest-of-ubuntu") and exe.name == "chromium":
            try:
                os.kill(int(entry.name), signal.SIGKILL)
            except OSError:
                pass
    yield


def _old(path: Path, hours: float = 3.0) -> None:
    ts = time.time() - hours * 3600
    os.utime(path, (ts, ts))


def _make_profile(root: Path, name: str, old: bool = True, size_kb: int = 8) -> Path:
    d = root / name
    (d / "Cache").mkdir(parents=True, exist_ok=True)
    f = d / "Cache" / "data"
    f.write_bytes(b"x" * (size_kb * 1024))
    if old:
        _old(d, 3.0)
        _old(f, 3.0)
    return d


def _run(env_extra: dict, root: Path, snap: Path, log: Path, dry_run: bool = False):
    env = dict(
        os.environ,
        TMP_CLEAN_ROOT=str(root),
        TMP_CLEAN_SNAP_ROOT=str(snap),
        TMP_CLEAN_LOG=str(log),
        TMP_CLEAN_AGE_HOURS="2",
        TMP_CLEAN_DRY_RUN="1" if dry_run else "0",
    )
    env.update(env_extra)
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60
    )


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "root"
    snap = root / "snap-private-tmp" / "snap.chromium" / "tmp"
    snap.mkdir(parents=True)
    log = tmp_path / "cleanup.log"
    return root, snap, log


def _wait_open(path: Path, timeout: float = 5.0) -> bool:
    """Wait until another process holds `path` open (the test must not race the script)."""
    target = str(path)
    deadline = time.time() + timeout
    while time.time() < deadline:
        for f in Path("/proc").glob("[0-9]*/fd/*"):
            try:
                if os.readlink(f) == target:
                    return True
            except OSError:
                continue
        time.sleep(0.05)
    return False


def test_deletes_old_profiles_keeps_fresh_locked_open_and_non_profiles(tree):
    root, snap, log = tree
    old1 = _make_profile(snap, "org.chromium.Chromium.aaaa1111")
    fresh = _make_profile(snap, "org.chromium.Chromium.bbbb2222", old=False)
    locked = _make_profile(snap, "org.chromium.Chromium.cccc3333")
    os.symlink("host-1234", locked / "SingletonLock")
    opened = _make_profile(snap, "org.chromium.Chromium.dddd4444")
    stray_old = _make_profile(root, "org.chromium.Chromium.eeee5555")
    stray_fresh = _make_profile(root, "playwright_chromiumdev_profile-ffff6666", old=False)

    other = root / "not_a_profile"
    other.mkdir()
    (other / "old.db").write_text("x")
    _old(other / "old.db")

    keep_target = root / "keep_target"
    keep_target.mkdir()
    (keep_target / "f").write_text("x")
    _old(keep_target / "f")
    os.symlink(keep_target, snap / "org.chromium.Chromium.link6666")

    holder = subprocess.Popen(
        [
            "python3",
            "-c",
            f"import os,time; os.open({str(opened / 'Cache' / 'data')!r}, os.O_RDONLY); time.sleep(60)",
        ]
    )
    try:
        assert _wait_open(opened / "Cache" / "data"), "holder should open the profile file"
        r = _run({}, root, snap, log)
        assert r.returncode == 0, r.stderr
        assert not old1.exists(), "old profile should be deleted"
        assert not stray_old.exists(), "old profile under /tmp root should be deleted"
        assert fresh.exists(), "fresh profile must be kept"
        assert locked.exists(), "profile with SingletonLock must be kept"
        assert opened.exists(), "profile with an open file must be kept"
        assert stray_fresh.exists(), "fresh profile must be kept"
        assert other.exists(), "non-profile directory must be kept"
        assert keep_target.exists(), "symlink target must not be followed/deleted"
        assert (snap / "org.chromium.Chromium.link6666").is_symlink()
        assert "deleted" in log.read_text()
    finally:
        holder.terminate()
        holder.wait(timeout=5)


def test_dry_run_deletes_nothing(tree):
    root, snap, log = tree
    old = _make_profile(snap, "org.chromium.Chromium.1111aaaa")
    r = _run({}, root, snap, log, dry_run=True)
    assert r.returncode == 0, r.stderr
    assert old.exists(), "dry run must not delete"
    assert "would delete" in log.read_text()


def test_skips_when_browser_process_is_running(tree):
    root, snap, log = tree
    old = _make_profile(snap, "org.chromium.Chromium.2222bbbb")
    bindir = root / "bin"
    bindir.mkdir()
    fake_browser = bindir / "chromium"
    # Copy a real ELF (python3) to a "chromium" name: the cleanup guard matches
    # /proc/<pid>/exe basename, so the copy must keep a real interpreter and a
    # blocking script. (coreutils here is a multicall binary, so a renamed sleep
    # or tail exits immediately with "unknown program".)
    blocker = bindir / "block.py"
    blocker.write_text("import time\ntime.sleep(60)\n")
    shutil.copy("/usr/bin/python3", fake_browser)
    proc = subprocess.Popen([str(fake_browser), str(blocker)])
    try:
        r = _run({}, root, snap, log)
        assert r.returncode == 0, r.stderr
        assert "skipped: browser process(es) running" in r.stdout
        assert old.exists(), "must not delete while a browser is running"
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    r2 = _run({}, root, snap, log)
    assert r2.returncode == 0, r2.stderr
    assert not old.exists(), "should clean once the browser exits"


def test_script_name_containing_playwright_still_cleans(tree):
    """Regression: the old guard did `pgrep -f 'chromium|playwright'`, which
    matched the script's own path, so it always skipped."""
    root, snap, log = tree
    old = _make_profile(snap, "org.chromium.Chromium.3333cccc")
    copied = root / "playwright_cleanup_test.sh"
    shutil.copy(SCRIPT, copied)
    copied.chmod(0o755)
    env = dict(
        os.environ,
        TMP_CLEAN_ROOT=str(root),
        TMP_CLEAN_SNAP_ROOT=str(snap),
        TMP_CLEAN_LOG=str(log),
        TMP_CLEAN_AGE_HOURS="2",
        TMP_CLEAN_DRY_RUN="0",
    )
    r = subprocess.run(["bash", str(copied)], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert not old.exists(), "must clean even when the script path contains 'playwright'"


def test_unreadable_root_is_skipped_not_deleted(tree):
    root, snap, log = tree
    hidden = root / "hidden"
    hidden.mkdir()
    _make_profile(hidden, "org.chromium.Chromium.7777ffff")
    os.chmod(hidden, 0o000)
    try:
        r = subprocess.run(
            ["bash", str(SCRIPT)],
            capture_output=True,
            text=True,
            timeout=30,
            env=dict(
                os.environ,
                TMP_CLEAN_ROOT=str(hidden),
                TMP_CLEAN_SNAP_ROOT=str(hidden / "nope"),
                TMP_CLEAN_LOG=str(log),
            ),
        )
        assert r.returncode == 0, r.stderr
        assert "not readable" in r.stdout
        assert "deleted" not in r.stdout
    finally:
        os.chmod(hidden, 0o700)


def test_report_mode_shows_counts(tree):
    root, snap, log = tree
    _make_profile(snap, "org.chromium.Chromium.6666ffff", old=False)
    r = subprocess.run(
        ["bash", str(SCRIPT), "--report"],
        capture_output=True,
        text=True,
        timeout=30,
        env=dict(os.environ, TMP_CLEAN_SNAP_ROOT=str(snap), TMP_CLEAN_LOG=str(log)),
    )
    assert r.returncode == 0
    assert "snap profiles:" in r.stdout
    assert "1 dirs" in r.stdout