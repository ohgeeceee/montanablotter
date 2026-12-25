import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from services.publishing import havre_jail_facebook


class HavreJailFacebookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "test.db"
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TABLE jail_bookings (
                id INTEGER PRIMARY KEY,
                county_slug TEXT,
                county_name TEXT,
                person_name TEXT,
                facility_name TEXT,
                booking_at TEXT,
                first_seen_at TEXT,
                last_seen_at TEXT,
                is_current INTEGER
            )
            """
        )
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        conn.execute(
            """
            INSERT INTO jail_bookings
                (county_slug, county_name, person_name, facility_name,
                 booking_at, first_seen_at, last_seen_at, is_current)
            VALUES ('hill', 'Hill', 'Doe, Jane', 'Hill County Detention Center',
                    ?, ?, ?, 1)
            """,
            (f"{today} 00:00:00", now.strftime("%Y-%m-%d %H:%M:%S"), now.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        conn.close()

        self.patcher = patch.object(havre_jail_facebook, "DB_PATH", str(self.db_path))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def test_resolve_roster_date_requires_fresh_data(self):
        conn = self._conn()
        try:
            self.assertEqual(
                havre_jail_facebook._resolve_roster_date(conn, None, require_fresh=True),
                datetime.now(timezone.utc).date().isoformat(),
            )
        finally:
            conn.close()

    def test_stale_roster_is_refused(self):
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE jail_bookings SET last_seen_at = datetime('now', '-2 days')"
            )
            conn.commit()
            with self.assertRaises(SystemExit):
                havre_jail_facebook._resolve_roster_date(conn, None, require_fresh=True)
        finally:
            conn.close()

    def test_new_booking_stats_and_caption_contain_no_names(self):
        conn = self._conn()
        try:
            new_count, current_count, updated, first_id = havre_jail_facebook._new_booking_stats(
                conn, datetime.now(timezone.utc).date().isoformat()
            )
            self.assertEqual(new_count, 1)
            self.assertEqual(current_count, 1)
            self.assertIsNotNone(first_id)
            updated_local = datetime.strptime(updated, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            ).astimezone(havre_jail_facebook.MT)
            caption = havre_jail_facebook._caption(
                new_count,
                current_count,
                updated_local,
                datetime.now(timezone.utc).date().isoformat(),
                f"https://mtblotter.com/booking/{first_id}",
            )
        finally:
            conn.close()
        self.assertIn("1 new booking today", caption)
        self.assertIn("1 person is currently booked", caption)
        self.assertIn("Direct booking record:", caption)
        self.assertIn(f"/booking/{first_id}", caption)
        self.assertIn("Havre", caption)
        self.assertNotIn("Doe, Jane", caption)

    def test_zero_new_bookings_caption(self):
        conn = self._conn()
        try:
            conn.execute("UPDATE jail_bookings SET booking_at = date('now', '-1 day')")
            conn.commit()
            new_count, current_count, _, _ = havre_jail_facebook._new_booking_stats(
                conn, datetime.now(timezone.utc).date().isoformat()
            )
            self.assertEqual(new_count, 0)
            self.assertEqual(current_count, 1)
            updated_local = datetime.now(havre_jail_facebook.MT)
            caption = havre_jail_facebook._caption(
                0,
                1,
                updated_local,
                datetime.now(timezone.utc).date().isoformat(),
                "https://mtblotter.com/jail-bookings/hill/new",
            )
        finally:
            conn.close()
        self.assertIn("No new bookings today", caption)
        self.assertIn("1 person is currently booked", caption)
        self.assertIn("Recent new bookings:", caption)
        self.assertNotIn("Doe, Jane", caption)

    def test_graphic_is_1080x1350(self):
        out_path = Path(self.tmp.name) / "poster.jpg"
        updated_local = datetime.now(havre_jail_facebook.MT)
        havre_jail_facebook._build_graphic(
            1, 32, updated_local, datetime.now(timezone.utc).date().isoformat(), str(out_path)
        )
        with Image.open(out_path) as image:
            self.assertEqual(image.size, (1080, 1350))

    def test_og_image_is_1200x630(self):
        out_path = Path(self.tmp.name) / "og.jpg"
        updated_local = datetime.now(havre_jail_facebook.MT)
        havre_jail_facebook._build_og_image(
            32,
            updated_local,
            datetime.now(timezone.utc).date().isoformat(),
            "https://mtblotter.com/booking/1",
            str(out_path),
        )
        with Image.open(out_path) as image:
            self.assertEqual(image.size, (1200, 630))

    def test_dry_run_json_has_count_and_no_names(self):
        out_path = Path(self.tmp.name) / "dry-run.jpg"
        og_path = Path(self.tmp.name) / "dry-run-og.jpg"
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            result = havre_jail_facebook.main(
                ["--dry-run", "--out", str(out_path), "--og-out", str(og_path)]
            )
        self.assertEqual(result, 0)
        output = buffer.getvalue()
        payload = json.loads(output)
        self.assertEqual(payload["new_bookings"], 1)
        self.assertEqual(payload["current_bookings"], 1)
        self.assertIn("/booking/", payload["roster_url"])
        self.assertTrue(payload["og_image_url"].endswith("/dry-run-og.jpg"))
        self.assertTrue(og_path.exists())
        self.assertNotIn("Doe, Jane", output)
        self.assertTrue(out_path.exists())