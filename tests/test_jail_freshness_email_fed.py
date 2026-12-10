"""check_jail_freshness: email-fed (Hill/Havre DOCX) coverage.

The Hill source row is deliberately is_enabled=0 because its roster arrives as
an emailed DOCX, so the enabled-only loop never evaluates it. These tests pin
the separate reconciliation against jail_booking_runs so a dead mailbox can no
longer starve Hills bookings silently.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "check_jail_freshness.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_jail_freshness_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _build_db(path: str, *, last_ok_at: str | None) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE jail_booking_sources (
            id INTEGER PRIMARY KEY,
            county_slug TEXT,
            county_name TEXT,
            is_enabled INTEGER,
            last_success_at TEXT,
            latest_error TEXT
        );
        CREATE TABLE jail_bookings (county_slug TEXT);
        CREATE TABLE jail_booking_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER,
            run_type TEXT,
            status TEXT,
            fetched_count INTEGER,
            completed_at TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO jail_booking_sources VALUES (37,'hill','Hill',0,NULL,'Online roster unavailable or unverified.')"
    )
    if last_ok := last_ok_at:
        conn.execute(
            "INSERT INTO jail_booking_runs (source_id,run_type,status,fetched_count,completed_at) "
            "VALUES (37,'email_docx','success',12,?)",
            (last_ok,),
        )
    conn.commit()
    conn.close()


class EmailFedFreshnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="freshness_test_")
        self.db = str(Path(self.tmp) / "t.db")
        self.module = _load_module()
        self._orig_print = self.module.print if hasattr(self.module, "print") else None

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self) -> tuple[int, str]:
        self.module.DB_PATH = self.db
        buf: deque[str] = deque()
        real_print = print
        try:
            self.module.print = lambda *a, **k: buf.append(" ".join(str(x) for x in a))
            rc = self.module.main()
        finally:
            self.module.print = real_print
        return rc, "\n".join(buf)

    def test_missing_roster_is_flagged_and_fails_the_run(self) -> None:
        _build_db(self.db, last_ok_at=None)
        rc, out = self._run()
        self.assertEqual(rc, 1)
        self.assertIn("EMAIL-FED STALE", out)
        self.assertIn("Hill (hill)", out)
        self.assertIn("no successful roster ingest ever", out)

    def test_stale_roster_beyond_window_is_flagged(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")
        _build_db(self.db, last_ok_at=old)
        rc, out = self._run()
        self.assertEqual(rc, 1)
        self.assertIn("EMAIL-FED STALE", out)

    def test_fresh_roster_is_not_flagged(self) -> None:
        recent = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        _build_db(self.db, last_ok_at=recent)
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("email_fed_stale=0", out)
        self.assertNotIn("EMAIL-FED STALE", out)


if __name__ == "__main__":
    unittest.main()
