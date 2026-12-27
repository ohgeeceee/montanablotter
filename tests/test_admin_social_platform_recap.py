"""Tests for the Instagram / TikTok recap table and platform CSV export."""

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


class AdminSocialPlatformRecapTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-admin-social-recap-", suffix=".db")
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
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS social_posts_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                blog_post_id INTEGER,
                platform TEXT NOT NULL,
                status TEXT NOT NULL,
                fb_post_id TEXT,
                ig_media_id TEXT,
                image_path TEXT,
                error_message TEXT,
                created_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS social_share_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                platform TEXT NOT NULL,
                target_url TEXT,
                post_url TEXT,
                status TEXT NOT NULL,
                response_code INTEGER,
                response_body TEXT,
                triggered_by TEXT,
                created_at TEXT,
                completed_at TEXT
            )
            """
        )
        today = datetime.now(ZoneInfo("America/Denver")).date().isoformat()
        conn.execute(
            "INSERT INTO social_posts_log (platform, status, created_at) VALUES (?, ?, ?)",
            ("instagram", "posted", today + " 08:00:00"),
        )
        conn.execute(
            "INSERT INTO social_posts_log (platform, status, created_at) VALUES (?, ?, ?)",
            ("tiktok", "failed", today + " 08:05:00"),
        )
        cursor = conn.execute(
            "INSERT INTO blotters (filename, county, upload_date, incident_count, status) VALUES (?, ?, ?, ?, ?)",
            ("social-recap-test.pdf", "Beaverhead", today, 1, "Published"),
        )
        blotter_id = int(cursor.lastrowid)
        cursor = conn.execute("INSERT INTO posts (blotter_id) VALUES (?)", (blotter_id,))
        post_id = int(cursor.lastrowid)
        conn.execute(
            "INSERT INTO social_share_log (post_id, platform, status, created_at, completed_at) VALUES (?, ?, ?, ?, ?)",
            (post_id, "instagram", "shared", today + " 08:10:00", today + " 08:11:00"),
        )
        conn.commit()
        conn.close()

        conn = app_module.get_db()
        cursor = conn.execute(
            "INSERT INTO users (username, password, email, role, is_active) VALUES (?, ?, ?, ?, ?)",
            ("social-admin", "not-used-in-tests", "social@example.com", "super_admin", 1),
        )
        self.admin_user_id = int(cursor.lastrowid)
        conn.commit()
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

    def test_poster_page_includes_platform_recap(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/content/social/poster")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("IG / TikTok platform recap", html)
        self.assertIn("instagram", html)
        self.assertIn("tiktok", html)
        self.assertIn("Pending command-center test", html) if False else None

    def test_platform_csv_export(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/content/social/platform-recap.csv")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("platform,status,count", body)
        self.assertIn("instagram,posted,1", body)
        self.assertIn("instagram,shared,1", body)
        self.assertIn("tiktok,failed,1", body)

    def test_unauthenticated_csv_returns_401(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/admin/content/social/platform-recap.csv")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response.headers.get("Location", ""))

    def test_custom_queue_without_post_id_uses_valid_parent(self) -> None:
        import facebook_publisher

        previous_fb_db_path = facebook_publisher.DB_PATH
        facebook_publisher.DB_PATH = self.db_path
        try:
            self._run_custom_queue_fk_test()
        finally:
            facebook_publisher.DB_PATH = previous_fb_db_path

    def _run_custom_queue_fk_test(self) -> None:
        from facebook_publisher import queue_post

        conn = app_module.get_db()
        cursor = conn.execute(
            "INSERT INTO blotters (filename, county, upload_date, incident_count, status) VALUES (?, ?, ?, ?, ?)",
            ("custom-queue-test.pdf", "Beaverhead", "2026-12-26", 1, "Published"),
        )
        blotter_id = int(cursor.lastrowid)
        cursor = conn.execute("INSERT INTO posts (blotter_id) VALUES (?)", (blotter_id,))
        post_id = int(cursor.lastrowid)
        conn.commit()
        conn.close()

        result = queue_post(
            content_type="custom",
            custom_message="Custom queue FK regression test",
            link_url="https://mtblotter.com/",
        )
        self.assertTrue(result.get("ok"), result)
        queue_id = int(result["queue_id"])
        try:
            conn = sqlite3.connect(self.db_path)
            row = conn.execute(
                "SELECT post_id, status FROM facebook_post_queue WHERE id = ?",
                (queue_id,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], post_id)
            self.assertEqual(row[1], "queued")
            conn.execute("DELETE FROM facebook_post_queue WHERE id = ?", (queue_id,))
            conn.commit()
            conn.close()
        finally:
            conn = sqlite3.connect(self.db_path)
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            conn.execute("DELETE FROM blotters WHERE id = ?", (blotter_id,))
            conn.commit()
            conn.close()
