"""Deduplication helpers for snapshot-style jail booking rows.

The Havre/Hill source is a daily email roster. Each roster creates a new row
for every person in that roster, so the same booking can appear several times
with different ids and ``is_current``/``release_at`` values that describe
roster presence, not the underlying booking. These helpers collapse those
snapshots to one row per person/booking before any public display or posting.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Optional

LATEST_ROWS_SQL = """
WITH ranked AS (
    SELECT jb.*,
           ROW_NUMBER() OVER (
               PARTITION BY jb.person_name, jb.booking_at
               ORDER BY jb.last_seen_at DESC, jb.id DESC
           ) AS rn
    FROM jail_bookings jb
    WHERE jb.county_slug = ?
)
SELECT * FROM ranked
WHERE rn = 1
"""


def _booking_day(row: sqlite3.Row) -> Optional[str]:
    """Return the booking date (YYYY-MM-DD), falling back to first_seen_at."""
    value = row["booking_at"] or row["first_seen_at"]
    if not value:
        return None
    text = str(value).strip()
    if len(text) >= 10:
        return text[:10]
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


def latest_booking_rows(
    conn: sqlite3.Connection,
    county_slug: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> list[sqlite3.Row]:
    """Return one row per person/booking, optionally filtered by booking date.

    ``start_date``/``end_date`` are ``YYYY-MM-DD`` strings and compare against
    the booking date (or first-seen date when booking_at is blank).
    """
    sql = LATEST_ROWS_SQL
    params: list[str] = [county_slug]
    conditions: list[str] = []
    if start_date:
        conditions.append("date(COALESCE(NULLIF(booking_at, ''), first_seen_at)) >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("date(COALESCE(NULLIF(booking_at, ''), first_seen_at)) <= ?")
        params.append(end_date)
    if conditions:
        sql = sql.replace("WHERE rn = 1", "WHERE rn = 1 AND " + " AND ".join(conditions))
    rows = conn.execute(sql, params).fetchall()
    return sorted(rows, key=lambda row: (_booking_day(row) or "", row["id"]), reverse=True)


def havre_new_booking_stats(
    conn: sqlite3.Connection,
    county_slug: str,
    roster_date: str,
) -> tuple[int, int, Optional[str], Optional[int]]:
    """Return (new bookings, current bookings, roster updated_at, first new id).

    New bookings are distinct people with a booking on ``roster_date``; released
    bookings are included because a booking made and released the same day is
    still a new booking. Snapshot rows for the same person/booking are collapsed.
    """
    rows = [
        row
        for row in latest_booking_rows(conn, county_slug, start_date=roster_date, end_date=roster_date)
        if _booking_day(row) == roster_date
    ]
    new_count = len({row["person_name"] for row in rows})
    first_id = rows[0]["id"] if rows else None

    current_row = conn.execute(
        """
        SELECT COUNT(*) AS n, MAX(last_seen_at) AS updated_at
        FROM jail_bookings
        WHERE county_slug = ? AND COALESCE(is_current, 1) = 1
        """,
        (county_slug,),
    ).fetchone()
    if not current_row or not current_row["n"]:
        raise SystemExit(f"No current {county_slug} jail bookings found; refusing to post.")
    return new_count, int(current_row["n"]), current_row["updated_at"], first_id


def havre_daily_diff(
    conn: sqlite3.Connection,
    county_slug: str,
    days: int = 7,
) -> list[dict]:
    """Return actual new-booking/release counts for the last ``days`` calendar days.

    Counts are distinct people per day, based on the latest snapshot row per
    person/booking. This avoids treating old roster snapshots as new bookings
    or releases.
    """
    rows = latest_booking_rows(conn, county_slug)
    new_by_day: dict[str, set[str]] = defaultdict(set)
    released_by_day: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        day = _booking_day(row)
        if day:
            new_by_day[day].add(row["person_name"])
        if row["booking_status"] == "released" and row["release_at"]:
            released_day = str(row["release_at"])[:10]
            if len(released_day) >= 10:
                released_by_day[released_day[:10]].add(row["person_name"])

    today = datetime.now(timezone.utc).date()
    result = []
    for offset in range(days):
        day = (today - timedelta(days=offset)).isoformat()
        result.append(
            {
                "label": datetime.strptime(day, "%Y-%m-%d").strftime("%a %-m/%-d"),
                "date": day,
                "new_count": len(new_by_day.get(day, set())),
                "released_count": len(released_by_day.get(day, set())),
            }
        )
    return result