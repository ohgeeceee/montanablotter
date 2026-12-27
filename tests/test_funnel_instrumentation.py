"""Tests for the lightweight funnel event endpoint and admin review page."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import app as app_module
import config
import init_db


class FunnelInstrumentationTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-funnel-", suffix=".db")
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
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO users (username, password, email, role, is_active) VALUES (?, ?, ?, ?, ?)",
            ("funnel-admin", "not-used-in-tests", "funnel@example.com", "ops", 1),
        )
        conn.commit()
        self.admin_user_id = int(conn.execute("SELECT id FROM users WHERE email = 'funnel@example.com'").fetchone()[0])
        conn.close()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _login(self, client):
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin_user_id)
            session["_fresh"] = True
            session["_csrf_token"] = "test-csrf-token"

    def test_funnel_endpoint_logs_anonymous_event(self) -> None:
        client = app_module.app.test_client()
        response = client.post(
            "/api/funnel/event",
            json={
                "event_type": "upgrade_prompt_shown",
                "source": "pricing:upgrade_prompt",
                "page_path": "/pricing",
                "plan": "plus",
                "county": "Missoula",
            },
        )
        self.assertEqual(response.status_code, 204)
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT event_type, source, page_path FROM subscribe_events WHERE event_type = 'upgrade_prompt_shown'"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[1], "pricing:upgrade_prompt:plus:Missoula")
        self.assertEqual(row[2], "/pricing")

    def test_funnel_admin_page_renders_counts(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/operations/funnel")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Funnel Events", html)
        self.assertIn("Events / 30d", html)
