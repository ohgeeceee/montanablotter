"""Tests for manual jail-roster retries from the Source Health admin page."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import app as app_module
import config
import init_db


def command_index(command: list[str], needle: str) -> int:
    return command.index(needle)


class AdminSourceHealthRetryTests(unittest.TestCase):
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

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scheduled_job_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_name TEXT NOT NULL,
                command_text TEXT NOT NULL,
                status TEXT NOT NULL,
                exit_code INTEGER,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_seconds REAL,
                log_path TEXT,
                output_excerpt TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scheduled_job_state (
                job_name TEXT PRIMARY KEY,
                last_status TEXT NOT NULL,
                last_exit_code INTEGER,
                last_started_at TEXT,
                last_finished_at TEXT,
                last_duration_seconds REAL,
                last_output_excerpt TEXT,
                updated_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO jail_booking_sources
                (county_slug, county_name, facility_name, roster_url, is_enabled)
            VALUES ('missoula', 'Missoula', 'Missoula County Detention Facility', 'https://example.invalid/roster', 1)
            """
        )
        conn.commit()
        conn.close()

        self.admin_user_id = self._create_admin_user()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _create_admin_user(self) -> int:
        conn = app_module.get_db()
        cursor = conn.execute(
            "INSERT INTO users (username, password, email, role, is_active) VALUES (?, ?, ?, ?, ?)",
            ("source-admin", "not-used-in-tests", "source@example.com", "ops", 1),
        )
        conn.commit()
        user_id = int(cursor.lastrowid)
        conn.close()
        return user_id

    def _login(self, client) -> None:
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin_user_id)
            session["_fresh"] = True
            session["_csrf_token"] = "test-csrf-token"

    def _post_retry(self, client, slug: str, csrf: bool = True):
        data = {}
        if csrf:
            data["csrf_token"] = "test-csrf-token"
        return client.post(f"/admin/operations/source-health/retry/{slug}", data=data, follow_redirects=False)

    def test_retry_queues_background_job_and_audits(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        with patch("blueprints.admin.operations.subprocess.Popen") as popen:
            response = self._post_retry(client, "missoula")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/operations/source-health", response.headers["Location"])
        self.assertEqual(popen.call_count, 1)

        args, kwargs = popen.call_args
        command = args[0]
        self.assertIn("--county", command)
        self.assertIn("missoula", command)
        self.assertIn("job_runner.py", command[1])
        self.assertEqual(kwargs["cwd"], os.path.dirname(self.db_path))
        self.assertEqual(kwargs["env"]["MB_DB_PATH"], self.db_path)
        self.assertEqual(kwargs["env"]["MB_ROSTER_RETRY"], "1")
        self.assertTrue(kwargs["start_new_session"])

        conn = sqlite3.connect(self.db_path)
        try:
            audit = conn.execute(
                "SELECT action, target_type, target_id FROM audit_logs WHERE action = ?",
                ("source_health.jail_retry",),
            ).fetchone()
            self.assertIsNotNone(audit)
            self.assertEqual(audit[1], "jail_booking_source")
        finally:
            conn.close()

    def test_missing_csrf_does_not_queue(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        with patch("blueprints.admin.operations.subprocess.Popen") as popen:
            response = self._post_retry(client, "missoula", csrf=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(popen.call_count, 0)

    def test_disabled_and_unknown_sources_are_rejected(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        with patch("blueprints.admin.operations.subprocess.Popen") as popen:
            self.assertEqual(self._post_retry(client, "does-not-exist").status_code, 302)
            self.assertEqual(popen.call_count, 0)

        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE jail_booking_sources SET is_enabled = 0 WHERE county_slug = 'missoula'")
        conn.commit()
        conn.close()
        with patch("blueprints.admin.operations.subprocess.Popen") as popen:
            self.assertEqual(self._post_retry(client, "missoula").status_code, 302)
            self.assertEqual(popen.call_count, 0)

    def test_sync_preserves_explicitly_disabled_source(self) -> None:
        """The booking-page sync must repair metadata but never re-enable a disabled source."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO jail_booking_sources
                    (county_slug, county_name, facility_name, roster_url, is_enabled)
                VALUES ('park', 'Park', 'Park County Detention Center',
                        'https://www.parkcounty.org/old/', 0)
                """
            )
            conn.commit()
        finally:
            conn.close()

        conn = sqlite3.connect(self.db_path)
        try:
            app_module._sync_jail_booking_sources(conn)
            row = conn.execute(
                "SELECT is_enabled, roster_url FROM jail_booking_sources WHERE county_slug = 'park'"
            ).fetchone()
        finally:
            conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row[0], 0, "sync re-enabled a source the admin had disabled")
        self.assertIn("parkcountymt.gov", row[1])

    def test_recent_failed_retry_is_deduplicated(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            finished = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO scheduled_job_state (job_name, last_status, last_finished_at, updated_at) VALUES (?, 'failed', ?, ?)",
                ("manual_jail_retry_missoula", finished, finished),
            )
            conn.commit()
        finally:
            conn.close()

        client = app_module.app.test_client()
        self._login(client)
        with patch("blueprints.admin.operations.subprocess.Popen") as popen:
            self.assertEqual(self._post_retry(client, "missoula").status_code, 302)
            self.assertEqual(popen.call_count, 0)

    def test_source_health_page_renders_manual_retry_history(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO scheduled_job_runs
                    (job_name, command_text, status, exit_code, started_at, finished_at,
                     duration_seconds, log_path, output_excerpt)
                VALUES ('manual_jail_retry_missoula', 'test', 'ok', 0, '2026-12-27 00:00:00',
                        '2026-12-27 00:01:00', 60.0, '/tmp/manual.log', 'ok')
                """
            )
            conn.commit()
        finally:
            conn.close()

        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/operations/source-health?family=jail")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Manual jail retries", html)
        self.assertIn("manual_jail_retry_missoula", html)

    def _add_zero_fetch_snapshot(self, slug: str, county: str, streak: int) -> None:
        from services.ops.source_health import ensure_schema

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            ensure_schema(conn)
            conn.execute(
                """
                INSERT INTO source_health_snapshots
                    (source_key, family, county, name, source_url, enabled, status,
                     last_new_record_at, last_fetch_at, created_at, last_error,
                     http_status, http_note, rows_total, rows_recent,
                     last_fetch_count, zero_fetch_streak, metrics_json, issues_json, checked_at)
                VALUES (?, 'jail', ?, ?, NULL, 1, 'incomplete',
                        '2026-12-20 00:00:00', '2026-12-27 00:00:00', '2026-12-27 00:00:00', NULL,
                        NULL, NULL, 1, 0, 0, ?, '{}',
                        ?, '2026-12-27 00:00:00')
                """,
                (f"jail:{slug}", county, county.title(), streak,
                 f'["0 fetched in {streak} consecutive successful runs"]'),
            )
            conn.commit()
        finally:
            conn.close()

    def test_retry_zero_fetch_queues_each_eligible_source(self) -> None:
        self._add_zero_fetch_snapshot("missoula", "Missoula", 3)
        self._add_zero_fetch_snapshot("granite", "Granite", 4)
        self._add_zero_fetch_snapshot("powell", "Powell", 5)
        conn = sqlite3.connect(self.db_path)
        try:
            for slug in ("granite", "powell"):
                conn.execute(
                    "INSERT INTO jail_booking_sources (county_slug, county_name, facility_name, roster_url, is_enabled) VALUES (?, ?, ?, 'https://example.invalid/roster', 1)",
                    (slug, slug.title(), f"{slug.title()} Jail"),
                )
            conn.commit()
        finally:
            conn.close()

        client = app_module.app.test_client()
        self._login(client)
        with patch("blueprints.admin.operations.subprocess.Popen") as popen:
            response = client.post(
                "/admin/operations/source-health/retry-zero-fetch",
                data={"csrf_token": "test-csrf-token"},
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(popen.call_count, 3)
        queued = {call.args[0][command_index(call.args[0], "--county") + 1] for call in popen.call_args_list}
        self.assertEqual(queued, {"missoula", "granite", "powell"})

        conn = sqlite3.connect(self.db_path)
        try:
            audit = conn.execute(
                "SELECT action, metadata_json FROM audit_logs WHERE action = 'source_health.zero_fetch_retry_bulk'"
            ).fetchone()
            self.assertIsNotNone(audit)
            self.assertIn('"queued": 3', audit[1])
        finally:
            conn.close()

    def test_retry_zero_fetch_skips_recent_and_disabled(self) -> None:
        self._add_zero_fetch_snapshot("missoula", "Missoula", 3)
        self._add_zero_fetch_snapshot("granite", "Granite", 4)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO jail_booking_sources (county_slug, county_name, facility_name, roster_url, is_enabled) VALUES ('granite', 'Granite', 'Granite Jail', 'https://example.invalid/roster', 1)"
            )
            conn.execute(
                "INSERT INTO jail_booking_sources (county_slug, county_name, facility_name, roster_url, is_enabled) VALUES ('powell', 'Powell', 'Powell Jail', 'https://example.invalid/roster', 0)"
            )
            finished = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO scheduled_job_state (job_name, last_status, last_finished_at, updated_at) VALUES (?, 'failed', ?, ?)",
                ("manual_jail_retry_missoula", finished, finished),
            )
            conn.commit()
        finally:
            conn.close()

        client = app_module.app.test_client()
        self._login(client)
        with patch("blueprints.admin.operations.subprocess.Popen") as popen:
            response = client.post(
                "/admin/operations/source-health/retry-zero-fetch",
                data={"csrf_token": "test-csrf-token"},
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(popen.call_count, 1)
        args = popen.call_args.args[0]
        self.assertIn("granite", args)

    def test_retry_zero_fetch_page_offers_bulk_action(self) -> None:
        self._add_zero_fetch_snapshot("missoula", "Missoula", 3)
        self._add_zero_fetch_snapshot("granite", "Granite", 4)
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/operations/source-health?family=jail")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Retry all 2 zero-fetch sources", response.get_data(as_text=True))

    def test_log_route_returns_tail(self) -> None:
        from services.ops.source_health import ensure_schema

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            ensure_schema(conn)
            conn.execute(
                """
                INSERT INTO source_health_snapshots
                    (source_key, family, county, name, source_url, enabled, status,
                     last_new_record_at, last_fetch_at, created_at, last_error,
                     http_status, http_note, rows_total, rows_recent,
                     last_fetch_count, zero_fetch_streak, metrics_json, issues_json, checked_at)
                VALUES ('jail:missoula', 'jail', 'Missoula', 'Missoula Jail', NULL, 1, 'incomplete',
                        '2026-12-20 00:00:00', '2026-12-27 00:00:00', '2026-12-27 00:00:00', NULL,
                        NULL, NULL, 1, 0, 0, 3, '{}', '["0 fetched in 3 consecutive successful runs"]',
                        '2026-12-27 00:00:00')
                """
            )
            conn.commit()
        finally:
            conn.close()

        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/operations/source-health?family=jail")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("0 fetched × 3 runs", html)
        self.assertIn(">Retry<", html)

    def test_log_route_returns_tail(self) -> None:
        log_dir = os.path.join(os.path.dirname(self.db_path), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "manual_jail_retry_missoula.log")
        with open(log_path, "w", encoding="utf-8") as handle:
            handle.write("line-1\nline-2\nline-3\n")

        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/operations/source-health/log/manual_jail_retry_missoula")
        self.assertEqual(response.status_code, 200)
        self.assertIn("line-1", response.get_data(as_text=True))
        self.assertIn("line-3", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
