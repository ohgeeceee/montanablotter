#!/usr/bin/env python3
"""Disable and purge jail-roster sources that are actually another state's county.

Verified 2026-12-23:

* garfield  -> garcosheriff.com          Garfield County, COLORADO (Glenwood Springs, CO 81601)
* carter    -> cartercountysheriff.us    Carter County, OKLAHOMA (Ardmore, OK 73401)
* prairie   -> myr2m.com                 Prairie County, ARKANSAS (De Valls Bluff, AR 72526)
* phillips  -> phillipscosheriff.com     Phillips County, KANSAS (Phillipsburg, KS 67460)

Montana's Garfield, Carter, Prairie and Phillips counties have no online roster
at these addresses. Rows ingested under them are out-of-state people stored
under a Montana county slug and must never be published.

The script refuses to touch a source whose stored roster_url does not match the
verified wrong-state domain, so a future registry change cannot turn this into
a blanket delete. Use --dry-run to preview, --apply to write.

    venv/bin/python3 scripts/ops/purge_wrong_state_jail_sources.py --dry-run
    venv/bin/python3 scripts/ops/purge_wrong_state_jail_sources.py --apply
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

DB_PATH = os.environ.get("MB_DB_PATH", "/opt/montanablotter/blotter.db")

WRONG_STATE = {
    "garfield": {
        "domain": "garcosheriff.com",
        "reason": "Garfield County, COLORADO (Glenwood Springs, CO 81601), not Garfield County, Montana (Jordan).",
    },
    "carter": {
        "domain": "cartercountysheriff.us",
        "reason": "Carter County, OKLAHOMA (Ardmore, OK 73401), not Carter County, Montana (Ekalaka).",
    },
    "prairie": {
        "domain": "myr2m.com",
        "reason": "Prairie County, ARKANSAS (De Valls Bluff, AR 72526), not Prairie County, Montana (Terry).",
    },
    "phillips": {
        "domain": "phillipscosheriff.com",
        "reason": "Phillips County, KANSAS (Phillipsburg, KS 67460), not Phillips County, Montana (Malta).",
    },
}


def host_of(url: str | None) -> str:
    if not url:
        return ""
    return urlparse(url).hostname or ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    parser.add_argument("--apply", action="store_true", help="disable sources and purge rows")
    args = parser.parse_args()
    if not args.dry_run and not args.apply:
        parser.error("choose --dry-run or --apply")

    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 60000")
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jail_booking_purges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                county_slug TEXT NOT NULL,
                source_url TEXT,
                reason TEXT NOT NULL,
                rows_purged INTEGER NOT NULL,
                photos_purged INTEGER NOT NULL,
                purged_at TEXT NOT NULL
            )
            """
        )

        total_rows = total_photos = 0
        for slug, meta in WRONG_STATE.items():
            src = conn.execute(
                "SELECT id, roster_url, is_enabled FROM jail_booking_sources WHERE county_slug = ?",
                (slug,),
            ).fetchone()
            rows = conn.execute(
                "SELECT COUNT(*) FROM jail_bookings WHERE county_slug = ?", (slug,)
            ).fetchone()[0]
            photos = conn.execute(
                """SELECT COUNT(*) FROM jail_booking_photos p
                   JOIN jail_bookings b ON b.id = p.booking_id
                   WHERE b.county_slug = ?""",
                (slug,),
            ).fetchone()[0]
            stored_host = host_of(src["roster_url"] if src else None)
            expected = meta["domain"].lower()
            ok_host = stored_host.lower().endswith(expected) or expected in stored_host.lower()
            print(
                f"{slug:10} rows={rows:4} photos={photos:3} enabled={src['is_enabled'] if src else '-'} "
                f"url={stored_host or '-'} expected={expected} host_ok={ok_host}"
            )
            if not ok_host:
                print(f"  REFUSING: stored URL does not match the verified wrong-state domain for {slug}.")
                continue
            total_rows += rows
            total_photos += photos
            if args.dry_run:
                continue

            with conn:  # transaction per county
                if photos:
                    conn.execute(
                        """DELETE FROM jail_booking_photos WHERE booking_id IN
                           (SELECT id FROM jail_bookings WHERE county_slug = ?)""",
                        (slug,),
                    )
                conn.execute("DELETE FROM jail_bookings WHERE county_slug = ?", (slug,))
                conn.execute(
                    """UPDATE jail_booking_sources
                       SET is_enabled = 0,
                           latest_error = ?,
                           updated_at = datetime('now')
                       WHERE county_slug = ?""",
                    (
                        f"DISABLED: wrong-state source. {meta['reason']} "
                        f"Rows purged {datetime.now(timezone.utc).isoformat(timespec='seconds')}.",
                        slug,
                    ),
                )
                conn.execute(
                    """INSERT INTO jail_booking_purges
                       (county_slug, source_url, reason, rows_purged, photos_purged, purged_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        slug,
                        src["roster_url"] if src else None,
                        meta["reason"],
                        rows,
                        photos,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    ),
                )

        print(f"\n{'DRY RUN — no changes written' if args.dry_run else 'Purge complete'}: "
              f"{total_rows} bookings and {total_photos} photos queued/removed.")
        if not args.dry_run:
            print("\nRemaining rows by slug:")
            for slug in WRONG_STATE:
                n = conn.execute(
                    "SELECT COUNT(*) FROM jail_bookings WHERE county_slug = ?", (slug,)
                ).fetchone()[0]
                enabled = conn.execute(
                    "SELECT COALESCE(is_enabled, 0) FROM jail_booking_sources WHERE county_slug = ?",
                    (slug,),
                ).fetchone()
                print(f"  {slug:10} rows={n:3} enabled={enabled[0] if enabled else 'missing'}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
