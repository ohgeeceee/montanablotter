"""Performance/regression tests for the /jail-bookings query path.

Covers:
  * suppression redaction still works when the lookup is batched (one query
    per request instead of one per row), including county-scoped entries;
  * the public API contract (limit, filters, summary keys) is unchanged;
  * the recent-runs query keeps returning the six newest runs, including
    runs that never recorded a completion time, and can be filtered by county;
  * the ingest-runs index used by the new query is part of schema setup.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta

import app as app_module
import config
import db as db_module
import init_db

WITHHELD = "Name withheld per privacy request"


def _iso(hours_ago: float) -> str:
    return (datetime.utcnow() - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")


class JailBookingsPerfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="mb-jail-perf-")
        self.db_path = os.path.join(self.tmp, "blotter.db")
        self._prev_paths = (config.DB_PATH, init_db.DB_PATH, app_module.config.DB_PATH)
        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        init_db.init_database()
        # The source-sync memo is per-process; reset so each test seeds its own.
        app_module._jail_sources_synced = False
        self._seed()
        self.client = app_module.app.test_client()

    def tearDown(self) -> None:
        config.DB_PATH, init_db.DB_PATH, app_module.config.DB_PATH = self._prev_paths
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed(self) -> None:
        conn = sqlite3.connect(self.db_path)
        # init_db.init_database() does not create suppressed_names (migrate()
        # does); the production DB has it. Create the same schema for the test.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS suppressed_names (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_name_normalized TEXT NOT NULL,
                county TEXT,
                request_id INTEGER,
                applied_by INTEGER,
                applied_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (request_id) REFERENCES name_suppression_requests(id) ON DELETE SET NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_suppressed_name "
            "ON suppressed_names(person_name_normalized, county)"
        )
        conn.execute(
            """
            INSERT INTO jail_booking_sources
                (county_slug, county_name, facility_name, roster_url, phone, is_enabled, is_featured)
            VALUES ('yellowstone', 'Yellowstone', 'Yellowstone County Detention Center',
                    'https://example.test/yellow', '406-555-0101', 1, 1)
            """
        )
        conn.execute(
            """
            INSERT INTO jail_booking_sources
                (county_slug, county_name, facility_name, roster_url, phone, is_enabled, is_featured)
            VALUES ('cascade', 'Cascade', 'Cascade County Detention Center',
                    'https://example.test/cascade', '406-555-0102', 1, 0)
            """
        )
        # County-wide suppression plus a Yellowstone-only one.
        conn.execute(
            "INSERT INTO suppressed_names (person_name_normalized, county) VALUES ('doe john', NULL)"
        )
        conn.execute(
            "INSERT INTO suppressed_names (person_name_normalized, county) VALUES ('rae smith', 'Yellowstone')"
        )

        def add(county_slug, county_name, name, hours_ago, current=1, charges=""):
            conn.execute(
                """
                INSERT INTO jail_bookings
                    (county_slug, county_name, facility_name, person_name, booking_at,
                     charges_summary, booking_status, is_current)
                VALUES (?, ?, ?, ?, ?, ?, 'current', ?)
                """,
                (
                    county_slug,
                    county_name,
                    f"{county_name} County Detention Center",
                    name,
                    _iso(hours_ago),
                    charges,
                    1 if current else 0,
                ),
            )

        # The newest rows must land on page 1 of the default 150-row view.
        add("yellowstone", "Yellowstone", "John Doe", 0.1, charges="John Doe - disorderly conduct")
        add("yellowstone", "Yellowstone", "Rae Smith", 0.5)
        add("cascade", "Cascade", "Rae Smith", 0.75)
        for i in range(249):
            add("yellowstone", "Yellowstone", f"Person {i:03d}", 1 + i * 0.5)
        for i in range(39):
            add("cascade", "Cascade", f"Cascade Person {i:03d}", 2 + i * 0.5)
        for i in range(20):
            add("yellowstone", "Yellowstone", f"Released Person {i:03d}", 3 + i, current=0)
        conn.commit()
        conn.close()

    def _api(self, query=""):
        response = self.client.get("/api/jail-bookings" + query)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_api_contract_limit_summary_and_filters(self):
        data = self._api()
        self.assertEqual(len(data["bookings"]), 50)  # page size is 50; "Load more" paginates
        self.assertEqual(data["summary"]["current_bookings"], 291)  # 249+3 yellow, 39 cascade
        self.assertEqual(set(data["filters"]), {"county", "status", "q"})
        self.assertEqual(set(data["summary"]), {"tracked_counties", "current_bookings", "new_24h", "featured_sources", "live_counties", "coverage"})

        yellow = self._api("?county=yellowstone")
        self.assertTrue(all(r["county_slug"] == "yellowstone" for r in yellow["bookings"]))
        self.assertEqual(len(yellow["bookings"]), 50)  # same 50-row page

        smith = self._api("?q=smith")
        self.assertEqual(len(smith["bookings"]), 2)
        names = {r["person_name"] for r in smith["bookings"]}
        self.assertIn(WITHHELD, names)  # Yellowstone entry suppressed
        self.assertIn("Rae Smith", names)  # Cascade entry is not

        released = self._api("?status=released")
        self.assertTrue(released["bookings"])
        self.assertTrue(all(r["is_current"] == 0 for r in released["bookings"]))

        today = datetime.utcnow().strftime("%Y-%m-%d")
        # The HTML context applies date filtering; /api/jail-bookings has
        # historically ignored the date param, so exercise it at the source.
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        dated_context = app_module._jail_booking_public_context(conn, date_filter=today)
        conn.close()
        self.assertTrue(dated_context["rows"])
        self.assertTrue(all(r["booking_at"][:10] == today for r in dated_context["rows"]))

    def test_suppressed_names_redacted_via_batched_lookup(self):
        data = self._api()
        by_name = {r["person_name"]: r for r in data["bookings"]}
        self.assertIn(WITHHELD, by_name)
        self.assertNotIn("John Doe", by_name)
        # A name appearing inside charges is masked too.
        self.assertNotIn("John Doe", json.dumps(data["bookings"]))
        # County-scoped suppression must not leak across counties.
        self.assertIn("Rae Smith", by_name)

    def test_context_redacts_rows_before_render(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        context = app_module._jail_booking_public_context(conn, county_filter="yellowstone")
        conn.close()
        names = {row["person_name"] for row in context["rows"]}
        self.assertIn(WITHHELD, names)
        self.assertNotIn("John Doe", names)
        # Charges mentioning a suppressed name are masked in the payload.
        self.assertNotIn("John Doe - disorderly conduct", json.dumps(context["rows"]))

    def test_suppression_lookup_is_one_query_per_request(self):
        statements = []
        real_connect = db_module.connect_db

        def traced_connect(**kwargs):
            conn = real_connect(**kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        original = db_module.connect_db
        db_module.connect_db = traced_connect
        try:
            # Warm the per-process source sync so the measured request is
            # steady-state (production: once per gunicorn worker).
            self.client.get("/api/jail-bookings")
            statements.clear()
            response = self.client.get("/api/jail-bookings")
            self.assertEqual(response.status_code, 200)
        finally:
            db_module.connect_db = original

        suppression_queries = [s for s in statements if "FROM suppressed_names" in s]
        # One batched load for the index, plus at most one text-redaction
        # pass per suppressed row whose charges mention the name. The old
        # path issued one lookup per row (~150).
        self.assertLessEqual(len(suppression_queries), 3, f"per-row suppression lookups: {len(suppression_queries)}")
        # Regression guard: the old path issued one lookup per row (~150).
        self.assertLess(len(statements), 60, f"too many statements per request: {len(statements)}")

    def test_decorating_rows_with_the_index_issues_no_queries(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        statements = []
        conn.set_trace_callback(statements.append)
        rows = conn.execute(
            "SELECT * FROM jail_bookings WHERE COALESCE(is_current, 1) = 1 LIMIT 150"
        ).fetchall()
        index = app_module._load_suppression_index(conn)
        statements.clear()
        decorated = [app_module._decorate_jail_booking_row(row, index) for row in rows]
        self.assertEqual(len(decorated), 150)
        self.assertEqual(statements, [], "row decoration must not query the database")
        self.assertTrue(any(row["person_name"] == WITHHELD for row in decorated))
        conn.close()

    def test_recent_runs_includes_incomplete_and_filters_by_county(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        source_id = conn.execute(
            "SELECT id FROM jail_booking_sources WHERE county_slug = 'yellowstone'"
        ).fetchone()[0]
        cascade_id = conn.execute(
            "SELECT id FROM jail_booking_sources WHERE county_slug = 'cascade'"
        ).fetchone()[0]

        def run(source_id, started, completed=None):
            cur = conn.execute(
                """
                INSERT INTO jail_booking_runs
                    (source_id, run_type, status, fetched_count, new_count, updated_count, missing_count,
                     started_at, completed_at)
                VALUES (?, 'manual', 'success', 1, 1, 0, 0, ?, ?)
                """,
                (source_id, started, completed),
            )
            return cur.lastrowid

        old_completed = run(source_id, _iso(30), _iso(29))
        mid_completed = run(source_id, _iso(5), _iso(4))
        incomplete_recent = run(source_id, _iso(2), None)
        incomplete_older = run(source_id, _iso(6), None)
        recent_completed = run(source_id, _iso(21), _iso(20))
        cascade_run = run(cascade_id, _iso(1), _iso(1))

        recent = app_module._jail_booking_recent_runs(conn, "")
        self.assertEqual(len(recent), 6)
        self.assertEqual(
            [row["id"] for row in recent],
            [cascade_run, incomplete_recent, mid_completed, incomplete_older, recent_completed, old_completed],
        )
        effective = [row["completed_at"] or row["started_at"] for row in recent]
        self.assertEqual(effective, sorted(effective, reverse=True))

        yellow = app_module._jail_booking_recent_runs(conn, "yellowstone")
        self.assertEqual(
            [row["id"] for row in yellow],
            [incomplete_recent, mid_completed, incomplete_older, recent_completed, old_completed],
        )
        self.assertTrue(all(row["county_name"] == "Yellowstone" for row in yellow))

        cascade = app_module._jail_booking_recent_runs(conn, "cascade")
        self.assertEqual([row["id"] for row in cascade], [cascade_run])
        conn.close()

    def test_runs_completed_index_is_part_of_schema(self):
        conn = sqlite3.connect(self.db_path)
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='jail_booking_runs'"
            )
        }
        conn.close()
        self.assertIn("idx_jail_booking_runs_completed", names)
        self.assertIn("idx_jail_booking_runs_incomplete", names)


if __name__ == "__main__":
    unittest.main()