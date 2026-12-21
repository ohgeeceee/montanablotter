#!/usr/bin/env python3
"""Verify booking photos end-to-end against a database copy.

Uses the real Flask app in test-client mode, so the running production service
is untouched. Checks:

* a booking with a photo renders an <img> pointing at the stored photo,
* the full-size and thumb URLs return the stored image with a good content type,
* a booking without a photo renders no photo markup,
* the jail bookings API exposes has_photo/photo_url,
* /sitemap-images.xml lists the stored photos.

Usage:
  MB_DB_PATH=/path/to/blotter.db venv/bin/python3 scripts/ops/verify_booking_photos.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(APP_ROOT))

import sqlite3  # noqa: E402


def main() -> int:
    db_path = os.environ.get("MB_DB_PATH") or str(APP_ROOT / "blotter.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    with_photo = conn.execute(
        """
        SELECT jb.id, jb.person_name, p.sha256
        FROM jail_bookings jb
        JOIN jail_booking_photos p ON p.booking_id = jb.id
        ORDER BY jb.id DESC LIMIT 1
        """
    ).fetchone()
    without_photo = conn.execute(
        """
        SELECT jb.id, jb.person_name
        FROM jail_bookings jb
        LEFT JOIN jail_booking_photos p ON p.booking_id = jb.id
        WHERE p.booking_id IS NULL
        ORDER BY jb.id DESC LIMIT 1
        """
    ).fetchone()
    conn.close()
    if not with_photo:
        print("FAIL: no booking photos found in", db_path)
        return 1

    os.environ.setdefault("MB_REQUIRE_SIGNIN", "false")
    os.environ.setdefault("MB_TURSO_ENABLED", "false")
    os.environ.setdefault("MB_PAGE_VIEWS_DB_PATH", "/home/ubuntu/tmp/page_views_verify.db")

    import app as app_module  # noqa: E402

    client = app_module.app.test_client()
    failures: list[str] = []

    def check(label: str, condition: bool, detail: str = "") -> None:
        if condition:
            print(f"PASS {label}")
        else:
            print(f"FAIL {label} {detail}")
            failures.append(label)

    detail = client.get(f"/booking/{with_photo['id']}")
    body = detail.get_data(as_text=True)
    check("detail with photo returns 200", detail.status_code == 200, str(detail.status_code))
    check(
        "detail includes stored photo img",
        f"/booking/{with_photo['id']}/photo/{with_photo['sha256']}.jpg" in body,
    )
    check("detail alt text present", 'alt="Booking photo for' in body)

    photo_url = f"/booking/{with_photo['id']}/photo/{with_photo['sha256']}.jpg"
    thumb_url = f"/booking/{with_photo['id']}/thumb/{with_photo['sha256']}.jpg"
    photo_resp = client.get(photo_url)
    check("full-size photo 200", photo_resp.status_code == 200, str(photo_resp.status_code))
    check("full-size image/jpeg", photo_resp.headers.get("Content-Type", "").startswith("image/"),
          photo_resp.headers.get("Content-Type", ""))
    check("full-size has bytes", len(photo_resp.data) > 1000, str(len(photo_resp.data)))
    check("full-size immutable cache", "immutable" in photo_resp.headers.get("Cache-Control", ""))

    thumb_resp = client.get(thumb_url)
    check("thumb 200", thumb_resp.status_code == 200, str(thumb_resp.status_code))
    check("thumb is smaller than full", len(thumb_resp.data) < len(photo_resp.data),
          f"{len(thumb_resp.data)} < {len(photo_resp.data)}")

    missing_url = f"/booking/{with_photo['id']}/photo/{'0' * 64}.jpg"
    check("unknown sha 404", client.get(missing_url).status_code == 404)

    if without_photo:
        detail2 = client.get(f"/booking/{without_photo['id']}")
        body2 = detail2.get_data(as_text=True)
        check("detail without photo 200", detail2.status_code == 200, str(detail2.status_code))
        check("detail without photo has no photo img", "Booking photo for" not in body2)

    api = client.get("/api/jail-bookings")
    check("api 200", api.status_code == 200, str(api.status_code))
    if api.status_code == 200:
        payload = api.get_json()
        rows = payload.get("bookings") or []
        with_photo_row = next((r for r in rows if r.get("has_photo")), None)
        check("api exposes has_photo", with_photo_row is not None)
        if with_photo_row:
            check("api photo_url", bool(with_photo_row.get("photo_url")), str(with_photo_row.get("photo_url")))

    sitemap = client.get("/sitemap-images.xml")
    check("image sitemap 200", sitemap.status_code == 200, str(sitemap.status_code))
    sitemap_body = sitemap.get_data(as_text=True)
    check("image sitemap has photo", f"/booking/{with_photo['id']}/photo/{with_photo['sha256']}.jpg" in sitemap_body)

    listing = client.get("/jail-bookings")
    check("listing 200", listing.status_code == 200, str(listing.status_code))
    listing_body = listing.get_data(as_text=True)
    check("listing renders thumbnails", "/thumb/" in listing_body)

    print()
    if failures:
        print(f"{len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print(f"All checks passed. Example booking: #{with_photo['id']} {with_photo['person_name']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())