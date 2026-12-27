"""Tests for the Newsroom Operations Command Center page and its JSON API.

Uses the same throwaway database/tenant pattern as the Part 2 admin tests:
never touch the production blotter.db, always clean up, and use a real
administrator session for authenticated assertions.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import app as app_module
import config
import init_db
import support_triage


class AdminCommandCenterTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-admin-cc-", suffix=".db")
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config["TESTING"] = True

        bootstrap = sqlite3.connect(self.db_path)
        bootstrap.execute(
            """
            CREATE TABLE IF NOT EXISTS subscribers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                counties TEXT DEFAULT '',
                token TEXT NOT NULL,
                active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        bootstrap.commit()
        bootstrap.close()

        init_db.init_database()
        init_db.migrate()
        conn = app_module.get_db()
        support_triage.ensure_support_tickets(conn)
        conn.commit()
        conn.close()
        self.admin_user_id = self._create_admin_user()
        self._seed_activity()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _create_admin_user(self, role: str = "super_admin") -> int:
        conn = app_module.get_db()
        cursor = conn.execute(
            """
            INSERT INTO users (username, password, email, role, is_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("cc-admin", "not-used-in-tests", "cc@example.com", role, 1),
        )
        conn.commit()
        user_id = int(cursor.lastrowid)
        conn.close()
        return user_id

    def _seed_activity(self) -> None:
        today = datetime.now(ZoneInfo("America/Denver")).date().isoformat()
        conn = app_module.get_db()
        cursor = conn.execute(
            "INSERT INTO blotters (filename, county, upload_date, incident_count, status) VALUES (?, ?, ?, ?, ?)",
            ("command-center-test.pdf", "Beaverhead", today, 1, "Published"),
        )
        blotter_id = int(cursor.lastrowid)
        conn.execute(
            """
            INSERT INTO records (blotter_id, incident, incident_type, county, date, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (blotter_id, "Arrest - test arrest", "Arrest", "Beaverhead", today, today + " 12:00:00"),
        )
        conn.execute(
            """
            INSERT INTO support_tickets
                (created_at, channel, sender_handle, category, urgency, summary, raw_message, has_attachments, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                today + " 12:01:00",
                "test",
                "cc-test@example.com",
                "test",
                "low",
                "Pending command-center test",
                "Pending command-center test",
                0,
                "pending_review",
            ),
        )
        conn.commit()
        conn.close()

    def _login(self, client) -> None:
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin_user_id)
            session["_fresh"] = True
            session["_csrf_token"] = "test-csrf-token"

    def test_unauthenticated_page_redirects_to_login(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/admin/command-center")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response.headers.get("Location", ""))

    def test_unauthenticated_api_returns_401(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/admin/api/command-center/dashboard")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["ok"], False)

    def test_authenticated_dashboard_renders_and_uses_counts(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/command-center")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Newsroom Operations Command Center", html)
        self.assertIn("Total records", html)
        self.assertIn("Today's arrests/bookings", html)
        self.assertIn("Active warrants", html)
        self.assertIn("Pending tickets", html)
        self.assertIn("Counties updated 24h", html)
        self.assertIn("System health", html)
        self.assertIn("Recent activity", html)
        self.assertIn("SQLite / disk", html)
        self.assertIn("/admin/operations/ingestion", html)
        self.assertIn("/admin/support", html)
        self.assertIn("/admin/content/social/poster", html)
        self.assertIn("Pending command-center test", html)
        self.assertIn("Arrest - test arrest", html)

    def test_json_api_returns_stats(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/api/command-center/dashboard")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["ok"], True) if "ok" in payload else None
        self.assertIn("stats", payload)
        self.assertIn("health", payload)
        self.assertIn("activity", payload)
        self.assertEqual(payload["stats"]["today_arrests"], 1)
        self.assertEqual(payload["stats"]["pending_tickets"], 1)
        self.assertEqual(payload["stats"]["total_records"], 1)

    def test_dashboard_does_not_leak_secret_values(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/command-center")
        html = response.get_data(as_text=True)
        for forbidden in ("META_CAPI_ACCESS_TOKEN", "FACEBOOK_APP_SECRET", "SENTINEL_", "BEGIN PRIVATE KEY"):
            self.assertNotIn(forbidden, html)
