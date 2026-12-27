"""Tests for zero-fetch streak detection in source health."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import init_db
import services.ops.source_health as source_health


class SourceHealthZeroFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-zero-fetch-", suffix=".db")
        os.close(fd)
        self.previous_db_path = init_db.DB_PATH
        init_db.DB_PATH = self.db_path
        init_db.init_database()
        init_db.migrate()

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            INSERT INTO jail_booking_sources
                (county_slug, county_name, facility_name, roster_url, is_enabled)
            VALUES ('test-county', 'Test County', 'Test Jail', 'https://example.invalid/roster', 1)
            """
        )
        source_id = int(conn.execute("SELECT id FROM jail_booking_sources WHERE county_slug='test-county'").fetchone()[0])
        for _ in range(3):
            conn.execute(
                """
                INSERT INTO jail_booking_runs
                    (source_id, run_type, status, fetched_count, new_count, updated_count,
                     missing_count, started_at, completed_at, notes)
                VALUES (?, 'scheduled', 'success', 0, 0, 0, 0,
                        datetime('now'), datetime('now'), 'zero-row test')
                """,
                (source_id,),
            )
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        init_db.DB_PATH = self.previous_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_zero_fetch_streak_is_reported(self) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            items = source_health.collect(conn, probe=False)
            source_health.store_snapshots(conn, items)
            dashboard = source_health.build_dashboard(conn)
        finally:
            conn.close()

        entry = next(e for e in dashboard["entries"] if e["source_key"] == "jail:test-county")
        self.assertEqual(entry["zero_fetch_streak"], 3)
        self.assertEqual(entry["last_fetch_count"], 0)
        self.assertTrue(any("0 fetched in 3 consecutive successful runs" in issue for issue in entry["issues"]))


if __name__ == "__main__":
    unittest.main()
