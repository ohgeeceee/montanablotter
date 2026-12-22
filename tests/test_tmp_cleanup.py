"""Tests for scripts/ops/tmp_cleanup.sh.

Covers the safety contract: age threshold, regular files only, open files
kept, sockets/FIFOs/directories/symlinks kept, dry-run mode.
"""
import os
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ops" / "tmp_cleanup.sh"


def _old(path: Path, hours: float = 3.0) -> None:
    ts = time.time() - hours * 3600
    os.utime(path, (ts, ts))


def _run(root: Path, log: Path, *, dry_run: bool = False):
    env = dict(
        os.environ,
        TMP_CLEAN_ROOT=str(root),
        TMP_CLEAN_LOG=str(log),
        TMP_CLEAN_AGE_HOURS="2",
        TMP_CLEAN_DRY_RUN="1" if dry_run else "0",
    )
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60
    )


def test_deletes_old_regular_files_and_keeps_new(tmp_path):
    old = tmp_path / "old.db"
    old.write_text("x")
    _old(old)
    new = tmp_path / "new.db"
    new.write_text("new")

    log = tmp_path / "cleanup.log"
    r = _run(tmp_path, log)

    assert r.returncode == 0, r.stderr
    assert not old.exists(), "old regular file should be deleted"
    assert new.exists(), "recent file must be kept"
    assert "deleted" in log.read_text()


def test_keeps_open_file_socket_fifo_dir_and_symlink(tmp_path):
    # open by a child process (Python keeps the fd open across exec)
    held = tmp_path / "held.db"
    held.write_text("x")
    _old(held)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import os,time; os.open({str(held)!r}, os.O_RDONLY); time.sleep(30)",
        ]
    )
    # sanity: fuser must see the open descriptor (fuser has no '--' support;
    # the cleanup script passes the absolute path directly, which is safe).
    def _fuser_open(args):
        for _ in range(100):
            if subprocess.run(["fuser", "-s"] + args).returncode == 0:
                return True
            time.sleep(0.05)
        return False

    assert _fuser_open([str(held)])
    try:
        # unix socket
        sock = tmp_path / "old.sock"
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(sock))

        # fifo
        fifo = tmp_path / "old.fifo"
        os.mkfifo(fifo)
        _old(fifo)

        # directory (with an old inner file; maxdepth 1 means inner is untouched)
        d = tmp_path / "olddir"
        d.mkdir()
        inner = d / "inner.db"
        inner.write_text("x")
        _old(inner)

        # symlink to an old target
        link = tmp_path / "old.link"
        os.symlink(held, link)

        log = tmp_path / "cleanup.log"
        r = _run(tmp_path, log)
        assert r.returncode == 0, r.stderr

        assert held.exists(), "open file must be kept"
        assert sock.exists(), "socket must be kept"
        assert stat.S_ISFIFO(os.lstat(fifo).st_mode), "fifo must be kept"
        assert d.is_dir(), "directory must be kept"
        assert link.is_symlink(), "symlink must be kept"
    finally:
        holder.terminate()
        holder.wait(timeout=5)
        s.close()


def test_dry_run_deletes_nothing(tmp_path):
    old = tmp_path / "old.db"
    old.write_text("x")
    _old(old)
    log = tmp_path / "cleanup.log"

    r = _run(tmp_path, log, dry_run=True)
    assert r.returncode == 0, r.stderr
    assert old.exists(), "dry run must not delete"
    assert "would delete" in r.stdout