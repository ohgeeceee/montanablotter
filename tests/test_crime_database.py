import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app as app_module
import config
import init_db


class CrimeDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-crime-db-", suffix=".db")
        os.close(fd)
        self.previous_paths = {
            "config": config.DB_PATH,
            "init_db": init_db.DB_PATH,
            "app": app_module.config.DB_PATH,
        }
        self._signin_patcher = patch.dict(os.environ, {"MB_REQUIRE_SIGNIN": "false"})
        self._signin_patcher.start()

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config["TESTING"] = True
        init_db.migrate()

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO blotters (filename, county, incident_count, status) "
                "VALUES ('test.pdf', 'GALLATIN', 2, 'processed')"
            )
            blotter_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO records "
                "(blotter_id, cfs_number, date, time, incident, incident_type, location, details, county, officer, charge_category) "
                "VALUES (?, 'TEST-1', '2026-12-01', '10:00:00', 'Test incident', 'TEST TYPE', '1 Main St', 'SECRET_RECORD_DETAILS', 'Gallatin', 'SECRET OFFICER', 'other')",
                (blotter_id,),
            )
            conn.execute(
                "INSERT INTO records "
                "(blotter_id, cfs_number, date, time, incident, incident_type, location, details, county, officer, charge_category) "
                "VALUES (?, 'TEST-2', '2026-12-02', '11:00:00', 'Second test incident', 'TEST TYPE 2', '2 Main St', 'SECRET_RECORD_DETAILS_2', 'Gallatin', NULL, NULL)",
                (blotter_id,),
            )
            conn.execute(
                "INSERT INTO crash_incidents "
                "(external_id, source, title, description, incident_type, severity, status, county, lat, lon, occurred_at, raw_html) "
                "VALUES ('TEST-CRASH-1', 'mhp_cad', 'Test crash', 'SECRET_CRASH_DESCRIPTION', 'crash', 'fatal', 'historical', 'Cascade', 46.0, -112.0, '2026-12-03 08:00:00', 'SECRET_RAW_HTML')"
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self) -> None:
        self._signin_patcher.stop()
        config.DB_PATH = self.previous_paths["config"]
        init_db.DB_PATH = self.previous_paths["init_db"]
        app_module.config.DB_PATH = self.previous_paths["app"]
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_overview_combines_sources_and_keeps_out_private_fields(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/api/crime-database/overview")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()

        self.assertEqual(payload["totals"]["records"], 2)
        self.assertEqual(payload["totals"]["crashes"], 1)
        self.assertEqual(payload["totals"]["combined_rows"], 3)
        self.assertEqual(payload["datasets"][0]["rows"], 2)
        self.assertEqual(payload["datasets"][1]["rows"], 1)
        self.assertEqual(payload["totals"]["combined_counties"], len(payload["counties"]))
        self.assertGreaterEqual(payload["totals"]["combined_counties"], 2)
        self.assertIn("unclassified", {row["category"] for row in payload["categories"]})

        serialized = str(payload)
        self.assertNotIn("SECRET_RECORD_DETAILS", serialized)
        self.assertNotIn("SECRET_CRASH_DESCRIPTION", serialized)
        self.assertNotIn("SECRET_RAW_HTML", serialized)
        self.assertNotIn("SECRET OFFICER", serialized)

    def test_public_page_renders_without_private_fields(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/crime-database")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Montana Crime Database", body)
        self.assertIn("Coverage at a glance", body)
        self.assertIn("Data quality and limitations", body)
        self.assertNotIn("SECRET_RECORD_DETAILS", body)
        self.assertNotIn("SECRET_CRASH_DESCRIPTION", body)
        self.assertNotIn("SECRET_RAW_HTML", body)

    def test_incident_api_returns_safe_fields_only(self) -> None:
        client = app_module.app.test_client()
        records = client.get("/api/crime-database/incidents?source=records&limit=10").get_json()
        self.assertEqual(records["total"], 2)
        self.assertEqual(len(records["rows"]), 2)
        self.assertEqual(set(records["rows"][0]), {"date", "time", "county", "incident_type", "agency_name"})
        self.assertNotIn("details", records["rows"][0])
        self.assertNotIn("SECRET_RECORD_DETAILS", str(records))

        crashes = client.get("/api/crime-database/incidents?source=crashes&limit=10").get_json()
        self.assertEqual(crashes["total"], 1)
        self.assertEqual(
            set(crashes["rows"][0]),
            {"occurred_at", "county", "incident_type", "severity", "highway", "mile_marker", "nearest_city"},
        )
        self.assertNotIn("description", crashes["rows"][0])
        self.assertNotIn("raw_html", crashes["rows"][0])
        self.assertNotIn("SECRET_CRASH_DESCRIPTION", str(crashes))

    def test_incident_api_filters_and_validates_source(self) -> None:
        client = app_module.app.test_client()
        filtered = client.get("/api/crime-database/incidents?source=records&county=GALLATIN&limit=1").get_json()
        self.assertEqual(filtered["total"], 2)
        self.assertEqual(len(filtered["rows"]), 1)
        self.assertEqual(filtered["rows"][0]["county"].upper(), "GALLATIN")

        bad = client.get("/api/crime-database/incidents?source=accidents")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.get_json()["error"], "source must be 'records' or 'crashes'")

    def test_csv_exports_are_aggregate_or_safe(self) -> None:
        client = app_module.app.test_client()
        counties = client.get("/api/crime-database/export.csv?format=counties")
        self.assertEqual(counties.status_code, 200)
        self.assertIn("text/csv", counties.content_type)
        county_text = counties.get_data(as_text=True)
        self.assertIn("county,records,crashes,total,population_2020,population_2024,records_per_100k,crashes_per_100k", county_text)
        self.assertIn("GALLATIN", county_text)
        self.assertNotIn("SECRET_RECORD_DETAILS", county_text)

        incidents = client.get("/api/crime-database/export.csv?format=incidents")
        self.assertEqual(incidents.status_code, 200)
        incident_text = incidents.get_data(as_text=True)
        self.assertIn("source,date,county", incident_text)
        self.assertNotIn("SECRET_RECORD_DETAILS", incident_text)
        self.assertNotIn("SECRET_CRASH_DESCRIPTION", incident_text)
        self.assertNotIn("SECRET_RAW_HTML", incident_text)

    def test_page_is_exempt_when_signin_wall_enabled(self) -> None:
        with patch.dict(os.environ, {"MB_REQUIRE_SIGNIN": "true"}):
            client = app_module.app.test_client()
            response = client.get("/crime-database")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("/login?next=", response.headers.get("Location", ""))

    def test_charge_trends_includes_unclassified(self) -> None:
        client = app_module.app.test_client()
        payload = client.get("/api/stats/charge-trends?months=24").get_json()
        self.assertIn("unclassified", payload["categories"])

    def test_static_sitemap_includes_crime_database(self) -> None:
        client = app_module.app.test_client()
        body = client.get("/sitemap-static.xml").get_data(as_text=True)
        self.assertIn("/crime-database", body)

    def test_county_alias_population_and_rates(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO crash_incidents "
                "(external_id, source, title, description, incident_type, severity, status, county, lat, lon, occurred_at, raw_html) "
                "VALUES ('TEST-CRASH-2', 'mhp_cad', 'Alias crash', NULL, 'crash', 'minor', 'historical', 'LEWIS & CLARK', 46.0, -112.0, '2026-12-04 09:00:00', NULL)"
            )
            conn.commit()
        finally:
            conn.close()

        client = app_module.app.test_client()
        payload = client.get("/api/crime-database/overview").get_json()
        counties = {row["county"]: row for row in payload["counties"]}
        self.assertIn("LEWIS AND CLARK", counties)
        self.assertNotIn("LEWIS & CLARK", counties)
        row = counties["LEWIS AND CLARK"]
        self.assertGreaterEqual(row["crashes"], 1)
        self.assertIsNotNone(row["population_2024"])
        self.assertIsNotNone(row["crashes_per_100k"])
        self.assertEqual(payload["totals"]["combined_counties"], len(payload["counties"]))
        self.assertEqual(payload["totals"]["crash_counties"], 2)

    def test_county_coverage_page_exposes_all_time_counts(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/county-coverage")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Blotter records", body)
        self.assertIn("Crash incidents", body)
        self.assertIn("Jail bookings", body)
        self.assertIn("Warrants", body)
