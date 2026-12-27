"""Tests for the Montana crime data observatory service and public page."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import app as app_module
import csv
import config
import init_db
import io


class MontanaObservatoryTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-observatory-", suffix=".db")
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
        conn.row_factory = sqlite3.Row
        # init_database seeds its own county list; make the fixture deterministic.
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS county_population (
                county TEXT PRIMARY KEY,
                population_2020 INTEGER NOT NULL,
                population_2024 INTEGER NOT NULL,
                source TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS crime_stats_county_year (
                county TEXT NOT NULL,
                year INTEGER NOT NULL,
                offense_class TEXT NOT NULL,
                offenses INTEGER NOT NULL DEFAULT 0,
                clearances INTEGER NOT NULL DEFAULT 0,
                agency_count INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'fbi_cde',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (county, year, offense_class)
            );
            CREATE TABLE IF NOT EXISTS crime_stats_agency_month (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ori TEXT NOT NULL,
                agency_name TEXT NOT NULL,
                county TEXT NOT NULL,
                offense_class TEXT NOT NULL,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                offenses INTEGER NOT NULL DEFAULT 0,
                clearances INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'fbi_cde',
                fetched_at TEXT NOT NULL,
                UNIQUE(ori, offense_class, year, month)
            );
            """
        )
        conn.execute("DELETE FROM county_population")
        conn.execute("DELETE FROM crime_stats_county_year")
        conn.execute("DELETE FROM crime_stats_agency_month")
        conn.execute("DELETE FROM records")
        conn.execute("DELETE FROM blotters")
        conn.execute("DELETE FROM crash_incidents")
        conn.executemany(
            "INSERT INTO county_population (county, population_2020, population_2024, source, updated_at) VALUES (?, ?, ?, 'test', '2026-12-27T00:00:00+00:00')",
            [
                ("TEST COUNTY", 1000, 1200),
                ("SECOND COUNTY", 2000, 2400),
            ],
        )
        conn.executemany(
            """
            INSERT INTO crime_stats_county_year
                (county, year, offense_class, offenses, clearances, agency_count, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'fbi_cde', '2026-12-27T00:00:00+00:00')
            """,
            [
                ("TEST COUNTY", 2024, "property", 10, 4, 2),
                ("TEST COUNTY", 2024, "violent", 5, 2, 2),
                ("TEST COUNTY", 2025, "property", 20, 8, 2),
                ("TEST COUNTY", 2025, "violent", 10, 4, 2),
                ("SECOND COUNTY", 2024, "property", 30, 10, 1),
                ("SECOND COUNTY", 2024, "violent", 7, 3, 1),
                ("SECOND COUNTY", 2025, "property", 40, 12, 1),
                ("SECOND COUNTY", 2025, "violent", 12, 5, 1),
                ("NOT SPECIFIED", 2024, "property", 1, 0, 1),
                ("NOT SPECIFIED", 2024, "violent", 1, 0, 1),
                ("NOT SPECIFIED", 2025, "property", 2, 0, 1),
                ("NOT SPECIFIED", 2025, "violent", 2, 0, 1),
            ],
        )
        conn.execute(
            """
            INSERT INTO crime_stats_agency_month
                (ori, agency_name, county, offense_class, year, month, offenses, clearances, source, fetched_at)
            VALUES ('MT0000000', 'Test Agency', 'TEST COUNTY', 'violent', 2025, 1, 3, 1, 'fbi_cde', '2026-12-27T00:00:00+00:00')
            """
        )
        cursor = conn.execute(
            "INSERT INTO blotters (filename, county, upload_date, incident_count, status) VALUES ('test.pdf', 'TEST COUNTY', '2026-12-26', 2, 'processed')"
        )
        blotter_id = int(cursor.lastrowid)
        conn.executemany(
            """
            INSERT INTO records
                (blotter_id, cfs_number, date, time, incident, incident_type, county,
                 details, normalization_status, date_parse_status, time_parse_status, created_at)
            VALUES (?, ?, '2026-12-26', '07:00', ?, 'Burglary', 'TEST COUNTY', 'details', 'normalized', 'ok', 'ok', datetime('now'))
            """,
            [
                (blotter_id, "CFS-1", "Test incident one"),
                (blotter_id, "CFS-2", "Test incident two"),
            ],
        )
        conn.execute(
            """
            INSERT INTO crash_incidents
                (external_id, source, title, incident_type, severity, county, lat, lon, occurred_at)
            VALUES ('TEST-CRASH-1', 'mhp_test', 'Test crash', 'crash', 'fatal', 'TEST COUNTY', 46.0, -110.0, '2026-12-26T07:00:00Z')
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _observatory(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            from services.crime_database.observatory import build_observatory

            return build_observatory(conn)
        finally:
            conn.close()

    def test_summary_separates_sources_and_residual(self) -> None:
        data = self._observatory()
        summary = data["summary"]
        self.assertEqual(summary["fbi"]["counties"], 2)
        self.assertEqual(summary["fbi"]["geographies"], 3)
        self.assertEqual(summary["fbi"]["not_specified_rows"], 4)
        self.assertEqual(summary["fbi"]["agency_count"], 1)
        self.assertEqual(summary["blotter"]["rows"], 2)
        self.assertEqual(summary["crashes"]["rows"], 1)
        self.assertEqual(summary["population"]["counties"], 2)
        self.assertEqual([row["year"] for row in summary["fbi"]["by_year"]], [2024, 2025])
        self.assertEqual(summary["fbi"]["offenses_total"], 134)  # 2024+2025 known counties
        self.assertEqual(summary["fbi"]["clearances_total"], 48)

    def test_county_rows_exclude_residual_and_compute_rates(self) -> None:
        data = self._observatory()
        counties = {row["county"]: row for row in data["counties"]}
        self.assertEqual(set(counties), {"Test County", "Second County"})
        test = counties["Test County"]
        self.assertEqual(test["fbi_2025_property"], 20)
        self.assertEqual(test["fbi_2025_violent"], 10)
        self.assertEqual(test["fbi_2025_total"], 30)
        self.assertEqual(test["fbi_10y_total"], 45)
        self.assertEqual(test["blotter_records"], 2)
        self.assertEqual(test["mhp_crashes"], 1)
        self.assertEqual(test["records_per_100k"], 166.7)
        self.assertEqual(test["crashes_per_100k"], 83.3)

    def test_quality_includes_residual_and_population_caveat(self) -> None:
        data = self._observatory()
        metrics = {row["metric"]: row["value"] for row in data["quality"]}
        self.assertIn("NOT SPECIFIED FBI rows", metrics)
        self.assertEqual(metrics["NOT SPECIFIED FBI rows"], "4")
        self.assertIn("Counties with 2024 population data", metrics)
        self.assertEqual(metrics["Counties with 2024 population data"], "2 of 56")

    def test_public_page_renders_observatory(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/montana-observatory")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Crime Data Observatory", html)
        self.assertIn("NOT SPECIFIED", html)
        self.assertIn("County snapshot", html)
        self.assertIn("Data quality and coverage", html)

    def test_api_counties_and_csv_share_the_same_rows(self) -> None:
        client = app_module.app.test_client()
        counties = client.get(
            "/api/montana-observatory/counties",
            headers={"X-Forwarded-For": "203.0.113.21"},
        )
        self.assertEqual(counties.status_code, 200)
        payload = counties.get_json()["counties"]
        self.assertEqual(len(payload), 2)
        by_name = {row["county"]: row for row in payload}
        self.assertEqual(set(by_name), {"Test County", "Second County"})
        self.assertEqual(by_name["Test County"]["fbi_2025_total"], 30)
        self.assertEqual(by_name["Second County"]["fbi_2025_total"], 52)

        csv_response = client.get(
            "/api/montana-observatory/export.csv",
            headers={"X-Forwarded-For": "203.0.113.22"},
        )
        self.assertEqual(csv_response.status_code, 200)
        self.assertEqual(csv_response.mimetype, "text/csv")
        csv_rows = list(csv.DictReader(io.StringIO(csv_response.get_data(as_text=True))))
        self.assertEqual(len(csv_rows), 2)
        csv_by_name = {row["county"]: row for row in csv_rows}
        self.assertEqual(set(csv_by_name), {"Test County", "Second County"})
        self.assertEqual(csv_by_name["Test County"]["fbi_2025_total"], "30")
        self.assertEqual(csv_by_name["Test County"]["blotter_records"], "2")
        self.assertEqual(csv_by_name["Test County"]["mhp_crashes"], "1")
        self.assertNotIn("details", csv_response.get_data(as_text=True).lower())
        self.assertNotIn("officer", csv_response.get_data(as_text=True).lower())


if __name__ == "__main__":
    unittest.main()
