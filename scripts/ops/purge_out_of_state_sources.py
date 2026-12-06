"""Disable and purge jail-roster sources that point at the wrong state.

Each entry below was verified to belong to a same-named county in another
state (or to publish no roster at all), yet its rows were being stored under a
Montana county slug. Run with --dry-run to preview.

    venv/bin/python3 scripts/ops/purge_out_of_state_sources.py --dry-run
    venv/bin/python3 scripts/ops/purge_out_of_state_sources.py
"""

from __future__ import annotations

import argparse
import sqlite3
import sys

DB_PATH = "/opt/montanablotter/blotter.db"

# slug -> reason (verified 2026-12)
WRONG_STATE = {
    "garfield": "garcosheriff.com = Garfield County, COLORADO (Glenwood Springs, CO)",
    "carter": "cartercountysheriff.us = Carter County, OKLAHOMA (Ardmore, OK)",
    "prairie": "myr2m.com/PrairieCoRoster = Prairie County, ARKANSAS (De Valls Bluff)",
    "deer-lodge": "adlc.us/169 is a directory page; parsed a street address as an inmate",
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        for slug, reason in WRONG_STATE.items():
            bookings = conn.execute(
                "SELECT COUNT(*) FROM jail_bookings WHERE county_slug = ?", (slug,)
            ).fetchone()[0]
            src = conn.execute(
                "SELECT is_enabled, latest_error FROM jail_booking_sources WHERE county_slug = ?", (slug,)
            ).fetchone()
            print(f"{slug:12} bookings={bookings:4}  enabled={src[0] if src else '?'}  {reason}")
            if args.dry_run:
                continue
            conn.execute(
                "UPDATE jail_booking_sources SET is_enabled = 0, latest_error = ?, updated_at = datetime('now') "
                "WHERE county_slug = ?",
                (f"DISABLED: wrong-state source. {reason}", slug),
            )
            conn.execute("DELETE FROM jail_bookings WHERE county_slug = ?", (slug,))
        if args.dry_run:
            conn.rollback()
            print("\n(dry run — no changes written)")
            return 0
        conn.commit()
        print("\nDone. Remaining rows:")
        for slug in WRONG_STATE:
            n = conn.execute("SELECT COUNT(*) FROM jail_bookings WHERE county_slug = ?", (slug,)).fetchone()[0]
            print(f"  {slug}: {n}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
