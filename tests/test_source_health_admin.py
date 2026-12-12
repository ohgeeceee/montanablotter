"""Admin page test for the per-source health dashboard."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone

import app as app_module
import config
import init_db
import services.ops.source_health as health


class SourceHealthAdminTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-source-health-", suffix=".db")
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config["TESTING"] = True

        init_db.init_database()
        init_db.migrate()

        conn = app_module.get_db()
        cursor = conn.execute(
            """
            INSERT INTO users (username, password, email, role, is_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("source-health-admin", "not-used-in-tests", "sh@example.com", "super_admin", 1),
        )
        conn.commit()
        self.admin_user_id = int(cursor.lastrowid)
        conn.close()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _login(self, client) -> None:
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin_user_id)
            session["_fresh"] = True
            session["_csrf_token"] = "test-csrf-token"

    def _seed_snapshot(self) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        health.ensure_schema(conn)
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        health.store_snapshots(
            conn,
            [
                health.SourceHealth(
                    source_key="jail:flathead",
                    family="jail",
                    county="Flathead",
                    name="Flathead County Detention Center",
                    url="https://apps.flathead.mt.gov/jailroster/",
                    enabled=True,
                    status="ok",
                    last_new_record_at=now,
                    last_fetch_at=now,
                    created_at=now,
                    http_status=200,
                    rows_total=267,
                    rows_recent=267,
                    metrics={"charges_known_rate": 1.0, "name_known_rate": 1.0,
                             "date_known_rate": 0.0, "agency_known_rate": 1.0},
                    issues=[],
                    checked_at=now,
                )
            ],
            now=datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc),
        )
        conn.close()

    def test_source_health_page_renders_snapshot(self) -> None:
        self._seed_snapshot()
        client = app_module.app.test_client()
        self._login(client)

        response = client.get("/admin/operations/source-health")
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Source Health", html)
        self.assertIn("Flathead County Detention Center", html)
        self.assertIn("jail:flathead", html)

    def test_source_health_page_requires_login(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/admin/operations/source-health")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin", response.headers["Location"])


if __name__ == "__main__":
    unittest.main()