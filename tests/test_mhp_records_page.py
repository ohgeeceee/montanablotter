"""Tests for the MHP crash/fatality records hub."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import app as app_module
import config
import init_db


class MhpRecordsPageTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-mhp-records-", suffix=".db")
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = getattr(app_module.config, "DB_PATH", None)

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config["TESTING"] = True

        init_db.init_database()
        init_db.migrate()
        self.client = app_module.app.test_client()
        self._insert_rows()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        if self.previous_app_db_path is not None:
            app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _insert_rows(self) -> None:
        conn = sqlite3.connect(self.db_path)
        rows = [
            (
                "MHP26CAD142225",
                "MHP CRASH FATAL — GLACIER",
                "crash",
                "fatal",
                1,
                "2026-12-10 10:09:01",
                "GLACIER",
                "US-2",
                "120",
                "US-2 / FATAL HIGHWAY",
                "AD12",
            ),
            (
                "MHP26CAD141818",
                "MHP CRASH FATAL — YELLOWSTONE",
                "crash",
                "fatal",
                0,
                "2026-12-09 08:41:58",
                "YELLOWSTONE",
                "I-94",
                "443",
                "I-94 E / MM443",
                "",
            ),
            (
                "MHP26CAD141727",
                "MHP CRASH INJURY — PARK",
                "crash",
                "serious",
                1,
                "2026-12-08 03:57:25",
                "PARK",
                "US-89",
                "27",
                "US-89 N / MM27",
                "AD04",
            ),
            (
                "MHP26CAD141700",
                "MHP CRASH NO INJURY — CARBON",
                "crash",
                "minor",
                0,
                "2026-12-07 06:00:00",
                "CARBON",
                "I-90",
                "20",
                "I-90 W / MM20",
                "",
            ),
        ]
        conn.executemany(
            """
            INSERT INTO crash_incidents
                (external_id, source, title, incident_type, severity, status, county,
                 highway, mile_marker, location, occurred_at, dui, cad_codes, raw_html)
            VALUES (?, 'mhp_cad', ?, ?, ?, 'historical', ?, ?, ?, ?, ?, ?, ?, '{}')
            """,
            [
                (eid, title, itype, severity, county, highway, mm, location, occurred, dui, codes)
                for eid, title, itype, severity, dui, occurred, county, highway, mm, location, codes in rows
            ],
        )
        conn.commit()
        conn.close()

    def test_page_renders_fatality_and_dui_sections(self):
        response = self.client.get("/mhp-records")
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn("MHP Crash &amp; Fatality Records", html)
        self.assertIn("Fatality records", html)
        self.assertIn("DUI-coded incidents", html)
        self.assertIn("Request a confidential crash report", html)
        self.assertIn("MHP26CAD142225", html)
        self.assertIn("MHP26CAD141818", html)
        self.assertIn("MHP26CAD141727", html)
        self.assertIn("AD06 alone is not treated as DUI", html)
        self.assertIn("MHPRecords@mt.gov", html)
        # Four inserted rows; two fatal, one serious, two DUI-coded.
        self.assertIn(">4<", html)
        self.assertIn(">2<", html)

    def test_missing_cad_table_renders_empty_state(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE crash_incidents")
        conn.commit()
        conn.close()

        response = self.client.get("/mhp-records")
        self.assertEqual(response.status_code, 200)
        self.assertIn("CAD data is not available yet", response.data.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()