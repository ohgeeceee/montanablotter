import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from services.jail_roster_utils import (
    havre_daily_diff,
    havre_new_booking_stats,
    latest_booking_rows,
)


class JailRosterDedupeTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """
            CREATE TABLE jail_bookings (
                id INTEGER PRIMARY KEY,
                county_slug TEXT,
                person_name TEXT,
                booking_at TEXT,
                release_at TEXT,
                booking_status TEXT,
                is_current INTEGER,
                first_seen_at TEXT,
                last_seen_at TEXT
            )
            """
        )

    def tearDown(self):
        self.conn.close()

    def _insert(self, person, booking_at, *, status, current, last_seen, release_at=None, row_id=None):
        self.conn.execute(
            """
            INSERT INTO jail_bookings
                (id, county_slug, person_name, booking_at, release_at,
                 booking_status, is_current, first_seen_at, last_seen_at)
            VALUES (?, 'hill', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row_id,
                person,
                booking_at,
                release_at,
                status,
                1 if current else 0,
                last_seen,
                last_seen,
            ),
        )

    def test_latest_rows_dedupe_snapshots(self):
        self._insert(
            "A, Person",
            "2026-12-20 00:00:00",
            status="released",
            current=False,
            last_seen="2026-12-21 00:00:00",
            row_id=1,
        )
        self._insert(
            "A, Person",
            "2026-12-20 00:00:00",
            status="current",
            current=True,
            last_seen="2026-12-25 00:00:00",
            row_id=2,
        )
        rows = latest_booking_rows(self.conn, "hill")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], 2)

    def test_new_stats_include_released_booking_and_ignore_duplicates(self):
        today = datetime.now(timezone.utc).date().isoformat()
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        # Current row booked yesterday; two snapshot rows for it.
        self._insert(
            "B, Existing",
            f"{yesterday} 00:00:00",
            status="current",
            current=True,
            last_seen=f"{today} 12:00:00",
            row_id=1,
        )
        self._insert(
            "B, Existing",
            f"{yesterday} 00:00:00",
            status="released",
            current=False,
            last_seen=f"{today} 11:00:00",
            row_id=2,
        )
        # Released booking today; should still count as a new booking.
        self._insert(
            "C, New",
            f"{today} 00:00:00",
            status="released",
            current=False,
            last_seen=f"{today} 13:00:00",
            release_at=f"{today} 13:00:00",
            row_id=3,
        )

        new_count, current_count, _, first_id = havre_new_booking_stats(
            self.conn, "hill", today
        )
        self.assertEqual(new_count, 1)
        self.assertEqual(current_count, 1)
        self.assertEqual(first_id, 3)

    def test_daily_diff_uses_latest_rows_not_snapshots(self):
        today = datetime.now(timezone.utc).date().isoformat()
        three_days = (datetime.now(timezone.utc).date() - timedelta(days=3)).isoformat()
        # Two snapshot rows for one booking; only one new-booking count.
        self._insert(
            "D, Duplicate",
            f"{today} 00:00:00",
            status="current",
            current=True,
            last_seen=f"{today} 12:00:00",
            row_id=1,
        )
        self._insert(
            "D, Duplicate",
            f"{today} 00:00:00",
            status="released",
            current=False,
            last_seen=f"{today} 11:00:00",
            row_id=2,
        )
        # One released booking three days ago.
        self._insert(
            "E, Released",
            f"{three_days} 00:00:00",
            status="released",
            current=False,
            last_seen=f"{three_days} 15:00:00",
            release_at=f"{three_days} 15:00:00",
            row_id=3,
        )

        diff = {row["date"]: row for row in havre_daily_diff(self.conn, "hill", 7)}
        self.assertEqual(diff[today]["new_count"], 1)
        self.assertEqual(diff[three_days]["released_count"], 1)


if __name__ == "__main__":
    unittest.main()