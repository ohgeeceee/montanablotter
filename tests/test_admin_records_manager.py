"""Tests for the Records Manager: filters, quick-edit API, bulk actions, export, delete."""

from __future__ import annotations

import csv
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone

import app as app_module
import config
import init_db


class AdminRecordsManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-admin-records-", suffix=".db")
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
        self.admin_user_id = self._create_admin_user()
        self.blotter_id = self._create_blotter()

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
            ("records-admin", "not-used-in-tests", "records@example.com", "ops", 1),
        )
        conn.commit()
        user_id = int(cursor.lastrowid)
        conn.close()
        return user_id

    def _create_blotter(self) -> int:
        conn = app_module.get_db()
        cursor = conn.execute(
            "INSERT INTO blotters (filename, county, upload_date, incident_count, status) VALUES (?, ?, ?, ?, ?)",
            ("records-manager-test.pdf", "Beaverhead", "2026-12-26", 2, "processed"),
        )
        conn.commit()
        blotter_id = int(cursor.lastrowid)
        conn.close()
        return blotter_id

    def _create_record(self, incident: str, county: str = "Beaverhead", status: str = "normalized") -> int:
        conn = app_module.get_db()
        cursor = conn.execute(
            """
            INSERT INTO records (
                blotter_id, cfs_number, date, time, incident, incident_type, location,
                details, county, officer, charge_category, normalization_status,
                normalization_notes, date_parse_status, time_parse_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                self.blotter_id,
                f"CFS-{self._next_cfs()}",
                "2026-12-26",
                "07:00",
                incident,
                "Burglary",
                "Bozeman",
                "Details",
                county,
                "Officer A",
                "Burglary",
                status,
                "test note",
                "ok",
                "ok",
            ),
        )
        conn.commit()
        record_id = int(cursor.lastrowid)
        conn.close()
        return record_id

    def _next_cfs(self) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT MAX(cfs_number) FROM records").fetchone()
        finally:
            conn.close()
        try:
            return int((row[0] or "CFS-0").split("-")[-1]) + 1
        except ValueError:
            return 1

    def _login(self, client) -> None:
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin_user_id)
            session["_fresh"] = True
            session["_csrf_token"] = "test-csrf-token"

    def _post(self, client, url: str, data: dict | None = None):
        payload = {"csrf_token": "test-csrf-token"}
        payload.update(data or {})
        return client.post(url, data=payload, follow_redirects=False)

    def test_anonymous_page_and_api_are_protected(self) -> None:
        client = app_module.app.test_client()
        self.assertEqual(client.get("/admin/operations/records").status_code, 302)
        self.assertEqual(client.get("/admin/api/records/1").status_code, 401)

    def test_page_populated_and_empty(self) -> None:
        self._create_record("Populated record")
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/operations/records")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Records Manager", html)
        self.assertIn("Populated record", html)
        self.assertIn("Quick-edit record", html)
        self.assertIn("Export CSV", html)

        empty = client.get("/admin/operations/records?q=no-such-value")
        self.assertEqual(empty.status_code, 200)
        self.assertIn("No records matched the current filters.", empty.get_data(as_text=True))

    def test_create_requires_csrf_and_valid_data(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        before = self._record_count()
        invalid = client.post(
            "/admin/operations/records/create",
            data={"csrf_token": "test-csrf-token", "blotter_id": str(self.blotter_id), "date": "2026-12-26", "county": "Beaverhead"},
            follow_redirects=False,
        )
        self.assertEqual(invalid.status_code, 302)
        self.assertEqual(self._record_count(), before)

        no_csrf = client.post(
            "/admin/operations/records/create",
            data={
                "blotter_id": str(self.blotter_id),
                "date": "2026-12-26",
                "incident": "No CSRF",
                "county": "Beaverhead",
            },
            follow_redirects=False,
        )
        # HTML writes reject missing CSRF with a redirect and no partial write.
        self.assertEqual(no_csrf.status_code, 302)
        self.assertEqual(self._record_count(), before)

        created = self._post(
            client,
            "/admin/operations/records/create",
            {
                "blotter_id": str(self.blotter_id),
                "date": "2026-12-26",
                "time": "09:00",
                "incident": "Created via manager",
                "county": "Beaverhead",
                "normalization_status": "normalized",
                "date_parse_status": "ok",
                "time_parse_status": "ok",
            },
        )
        self.assertEqual(created.status_code, 302)
        self.assertEqual(self._record_count(), before + 1)

    def test_quick_edit_api_updates_and_requires_csrf(self) -> None:
        record_id = self._create_record("Original incident")
        client = app_module.app.test_client()
        self._login(client)

        no_csrf = client.post(
            f"/admin/api/records/{record_id}",
            json={"incident": "Changed without CSRF"},
        )
        self.assertEqual(no_csrf.status_code, 400)
        self.assertEqual(self._get_record(record_id)["incident"], "Original incident")

        response = client.post(
            f"/admin/api/records/{record_id}",
            json={"incident": "Updated incident", "normalization_status": "partial"},
            headers={"X-CSRF-Token": "test-csrf-token"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["record"]["incident"], "Updated incident")
        self.assertEqual(payload["record"]["normalization_status"], "partial")
        self.assertEqual(self._get_record(record_id)["incident"], "Updated incident")

    def test_bulk_status_and_delete_are_audited(self) -> None:
        first = self._create_record("Bulk first")
        second = self._create_record("Bulk second", county="Missoula")
        client = app_module.app.test_client()
        self._login(client)

        status_response = self._post(
            client,
            "/admin/operations/records/bulk",
            {"action": "set_normalization", "status": "partial", "ids": [first, second]},
        )
        self.assertEqual(status_response.status_code, 302)
        self.assertEqual(self._get_record(first)["normalization_status"], "partial")
        self.assertEqual(self._get_record(second)["normalization_status"], "partial")
        self.assertTrue(self._audit_exists("records.bulk_normalization"))

        delete_response = self._post(
            client,
            "/admin/operations/records/bulk",
            {"action": "delete", "ids": [first, second]},
        )
        self.assertEqual(delete_response.status_code, 302)
        self.assertIsNone(self._get_record(first))
        self.assertIsNone(self._get_record(second))
        self.assertTrue(self._audit_exists("records.bulk_delete"))

    def test_export_csv_has_expected_columns_and_filter(self) -> None:
        self._create_record("Exportable record", county="Missoula")
        client = app_module.app.test_client()
        self._login(client)
        response = client.get("/admin/operations/records/export.csv?county=Missoula")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/csv")
        rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["county"], "Missoula")
        self.assertEqual(rows[0]["incident"], "Exportable record")

    def test_xss_in_incident_is_escaped(self) -> None:
        self._create_record("<script>alert('xss')</script>")
        client = app_module.app.test_client()
        self._login(client)
        html = client.get("/admin/operations/records").get_data(as_text=True)
        self.assertNotIn("<script>alert('xss')</script>", html)
        self.assertIn("&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;", html)

    def _record_count(self) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM records").fetchone()[0])
        finally:
            conn.close()

    def _get_record(self, record_id: int) -> dict | None:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _audit_exists(self, action: str) -> bool:
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT 1 FROM audit_logs WHERE action = ? LIMIT 1", (action,)).fetchone() is not None
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
