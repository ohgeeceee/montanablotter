#!/usr/bin/env python3
"""
Daily Hill County (Havre) new-bookings Facebook poster.

Builds a 4:5 (1080x1350) branded card showing the number of new Havre jail
bookings that day plus the current booking count, with a no-names summary and
direct link to the full booking list on the Montana Blotter Facebook page.

Usage:
    python services/publishing/havre_jail_facebook.py --dry-run
    python services/publishing/havre_jail_facebook.py --queue
    python services/publishing/havre_jail_facebook.py --publish

The default action is --dry-run so a human can review the card and caption
before anything reaches Facebook. The cron uses --publish. The job requires a
fresh Havre/Hill County roster (the daily DOCX email lands around 13:24 UTC);
if the latest current roster is from an earlier day, it refuses to post rather
than republish stale data.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import config
import facebook_publisher
from facebook_publisher import publish_queue_item, queue_post
from services.jail_roster_utils import havre_new_booking_stats

DB_PATH = config.DB_PATH
BASE_URL = (getattr(config, "BASE_URL", "") or "https://mtblotter.com").rstrip("/")
STATIC_SOCIAL = os.path.normpath(os.path.join(os.path.dirname(__file__), "../../static/social"))
MT = ZoneInfo("America/Denver")

COUNTY_SLUG = "hill"
COUNTY_NAME = "Hill"
FACILITY_NAME = "Hill County Detention Center"
CITY = "Havre"
ROSTER_PATH = "/jail-bookings/hill"
ROSTER_ANCHOR = "#currently-booked"
UTM_SOURCE = "facebook"
UTM_MEDIUM = "social"
UTM_CAMPAIGN = "mtblotter_havre_roster"
UTM_CONTENT = "daily_poster"

HASHTAGS = "#Montana #HavreMT #HillCounty #JailBookings #PublicSafety"

_FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

_NAVY = (18, 29, 54)
_NAVY_LIGHT = (27, 42, 74)
_GOLD = (201, 168, 76)
_WHITE = (255, 255, 255)
_MUTED = (176, 188, 212)
_LINE = (62, 78, 116)
_DARK_TEXT = (18, 29, 54)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _resolve_roster_date(
    conn: sqlite3.Connection,
    requested: Optional[str],
    *,
    require_fresh: bool,
) -> str:
    """Return the roster date to publish.

    With no --date, use the latest current Hill County snapshot. When require_fresh
    is true (the daily cron path), refuse to publish if that snapshot is not from
    today's UTC date.
    """
    if requested:
        try:
            return datetime.strptime(requested, "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise SystemExit(f"Invalid --date {requested!r}; use YYYY-MM-DD") from exc

    today = datetime.now(timezone.utc).date()
    row = conn.execute(
        """
        SELECT MAX(date(last_seen_at)) AS d, MAX(last_seen_at) AS updated_at
        FROM jail_bookings
        WHERE county_slug = ? AND is_current = 1
        """,
        (COUNTY_SLUG,),
    ).fetchone()
    if not row or not row["d"]:
        raise SystemExit("No current Hill County jail bookings found; refusing to post.")

    latest_date = date.fromisoformat(str(row["d"]))
    if require_fresh and latest_date != today:
        raise SystemExit(
            "Fresh Hill County roster not available for "
            f"{today.isoformat()}; latest current roster is {row['d']} "
            f"({row['updated_at']}). Refusing to post stale data."
        )
    return latest_date.isoformat()


def _new_booking_stats(
    conn: sqlite3.Connection, roster_date: str
) -> tuple[int, int, Optional[str], Optional[int]]:
    """Return (new bookings, current, roster updated_at, first new booking id)."""
    return havre_new_booking_stats(conn, COUNTY_SLUG, roster_date)


def _font(path: str, size: int):
    from PIL import ImageFont

    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _text_width(draw, text: str, font) -> float:
    try:
        return draw.textlength(text, font=font)
    except Exception:
        return len(text) * font.size * 0.6


def _fit_font(draw, text: str, path: str, start_size: int, min_size: int, max_width: int):
    size = start_size
    font = _font(path, size)
    while size > min_size and _text_width(draw, text, font) > max_width:
        size -= 2
        font = _font(path, size)
    return font


def _build_graphic(
    new_count: int,
    current_count: int,
    updated_local: datetime,
    roster_date: str,
    out_path: str,
) -> str:
    """Render the 1080x1350 Havre new-bookings card. Returns the absolute path."""
    from PIL import Image, ImageDraw

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    width, height = 1080, 1350
    img = Image.new("RGB", (width, height), _NAVY)
    draw = ImageDraw.Draw(img)

    # Subtle top-right glow panel.
    draw.ellipse([width - 430, -320, width + 160, 420], fill=_NAVY_LIGHT)

    # Brand header.
    draw.rectangle([0, 0, width, 14], fill=_GOLD)
    font_brand = _font(_FONT_BOLD, 30)
    font_kicker = _font(_FONT_BOLD, 26)
    font_date = _font(_FONT_BOLD, 38)
    font_title = _fit_font(draw, "New Havre Jail Bookings", _FONT_BOLD, 74, 48, width - 140)
    font_label = _font(_FONT_BOLD, 44)
    font_small = _font(_FONT_REG, 26)
    font_tiny = _font(_FONT_REG, 22)

    draw.text((70, 52), "MONTANA BLOTTER", font=font_brand, fill=_GOLD)
    draw.text((width - 70, 58), "DAILY NEW BOOKINGS", font=font_tiny, fill=_MUTED, anchor="ra")

    draw.text((70, 118), "HILL COUNTY DETENTION CENTER", font=font_kicker, fill=_MUTED)
    draw.text((70, 154), "Havre, Montana", font=font_small, fill=_WHITE)

    draw.text((70, 218), "New Havre Jail Bookings", font=font_title, fill=_WHITE)
    date_long = datetime.strptime(roster_date, "%Y-%m-%d").strftime("%A, %B %d, %Y").replace(" 0", " ")
    draw.text((70, 330), date_long, font=font_date, fill=_WHITE)
    draw.rectangle([70, 404, width - 70, 408], fill=_LINE)

    # Headline new-booking count.
    number_font = _font(_FONT_BOLD, 260)
    number_text = str(new_count)
    if _text_width(draw, number_text, number_font) > 620:
        number_font = _fit_font(draw, number_text, _FONT_BOLD, 260, 140, 620)
    draw.text((70, 440), number_text, font=number_font, fill=_WHITE)

    if new_count == 1:
        label = "new booking today"
    else:
        label = "new bookings today"
    draw.text((70, 720), label, font=font_label, fill=_GOLD)

    current_noun = "person" if current_count == 1 else "people"
    draw.text(
        (70, 790),
        f"{current_count} {current_noun} currently booked",
        font=font_small,
        fill=_MUTED,
    )
    draw.text(
        (70, 844),
        f"Roster updated {updated_local.strftime('%-I:%M %p %Z').lstrip('0')}",
        font=font_small,
        fill=_MUTED,
    )
    draw.text(
        (70, 888),
        "Source: Havre Police Department daily email",
        font=_font(_FONT_REG, 24),
        fill=_MUTED,
    )
    draw.text(
        (70, 932),
        "New bookings • Booking dates • Charges • Full list",
        font=_font(_FONT_REG, 24),
        fill=_MUTED,
    )

    # CTA tile.
    draw.rounded_rectangle([70, 980, width - 70, 1098], radius=24, fill=_GOLD)
    draw.text(
        (98, 1006),
        f"{BASE_URL}{ROSTER_PATH}",
        font=_fit_font(draw, f"{BASE_URL}{ROSTER_PATH}", _FONT_BOLD, 34, 22, width - 260),
        fill=_DARK_TEXT,
    )
    draw.text((width - 112, 1012), "→", font=_font(_FONT_BOLD, 54), fill=_DARK_TEXT, anchor="ra")

    # Footer / policy.
    draw.rectangle([70, 1130, width - 70, 1134], fill=_LINE)
    draw.text((70, 1158), "A booking is not proof of guilt.", font=_font(_FONT_BOLD, 30), fill=_WHITE)
    draw.text((70, 1206), "Status can change at any time.", font=font_small, fill=_MUTED)
    draw.text(
        (70, 1246),
        "Montana Blotter is not affiliated with Hill County or the Havre Police Department.",
        font=_font(_FONT_REG, 22),
        fill=_MUTED,
    )
    draw.text((70, 1312), "HAVRE, MONTANA • HILL COUNTY", font=font_tiny, fill=_MUTED)

    img.save(out_path, "JPEG", quality=92)
    return out_path


def _build_og_image(
    current_count: int,
    updated_local: datetime,
    roster_date: str,
    link_url: str,
    out_path: str,
) -> str:
    """Render the 1200x630 Facebook/Twitter card for the Havre roster page."""
    from PIL import Image, ImageDraw

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    width, height = 1200, 630
    img = Image.new("RGB", (width, height), _NAVY)
    draw = ImageDraw.Draw(img)

    draw.rectangle([0, 0, width, 14], fill=_GOLD)
    font_brand = _font(_FONT_BOLD, 28)
    font_tiny = _font(_FONT_REG, 20)
    font_title = _fit_font(
        draw,
        "Havre Daily Roster",
        _FONT_BOLD,
        54,
        28,
        width - 220,
    )
    font_date = _font(_FONT_BOLD, 28)
    font_number = _font(_FONT_BOLD, 150)
    font_label = _font(_FONT_BOLD, 34)
    font_small = _font(_FONT_REG, 24)

    draw.text((60, 40), "MONTANA BLOTTER", font=font_brand, fill=_GOLD)
    draw.text((width - 60, 46), "HAVRE, MONTANA", font=font_tiny, fill=_MUTED, anchor="ra")
    draw.text((60, 100), "Havre Daily Roster", font=font_title, fill=_WHITE)

    date_long = datetime.strptime(roster_date, "%Y-%m-%d").strftime("%A, %B %d, %Y").replace(" 0", " ")
    draw.text((60, 180), date_long, font=font_date, fill=_WHITE)

    number_text = str(current_count)
    if _text_width(draw, number_text, font_number) > 520:
        font_number = _fit_font(draw, number_text, _FONT_BOLD, 150, 100, 520)
    draw.text((60, 230), number_text, font=font_number, fill=_WHITE)

    label = "current roster"
    draw.text((60, 410), label, font=font_label, fill=_GOLD)

    current_noun = "person" if current_count == 1 else "people"
    draw.text(
        (60, 465),
        f"{current_count} {current_noun} currently booked",
        font=font_small,
        fill=_MUTED,
    )
    draw.text(
        (60, 505),
        f"Roster updated {updated_local.strftime('%-I:%M %p %Z').lstrip('0')}",
        font=font_small,
        fill=_MUTED,
    )
    draw.text(
        (60, 550),
        link_url,
        font=_fit_font(draw, link_url, _FONT_BOLD, 24, 18, width - 180),
        fill=_WHITE,
    )
    draw.text((60, 595), "A booking is not proof of guilt.", font=font_tiny, fill=_MUTED)

    img.save(out_path, "JPEG", quality=92)
    return out_path


def _caption(
    new_count: int,
    current_count: int,
    updated_local: datetime,
    roster_date: str,
    roster_url: str,
) -> str:
    date_long = datetime.strptime(roster_date, "%Y-%m-%d").strftime("%B %d, %Y").replace(" 0", " ")
    updated = updated_local.strftime("%-I:%M %p %Z").lstrip("0")
    current_noun = "person" if current_count == 1 else "people"
    current_verb = "is" if current_count == 1 else "are"
    if "/booking/" in roster_url:
        link_lead = "Direct booking record:"
    elif "/jail-bookings/hill/new/" in roster_url:
        link_lead = "All new bookings:"
    elif roster_url.rstrip("/").endswith("/jail-bookings/hill/new"):
        link_lead = "Recent new bookings:"
    else:
        link_lead = "Full booking list:"
    if new_count == 0:
        new_lead = "No new bookings today at Hill County Detention Center."
    elif new_count == 1:
        new_lead = "1 new booking today at Hill County Detention Center."
    else:
        new_lead = f"{new_count} new bookings today at Hill County Detention Center."
    return (
        f"Hill County Jail — Havre, MT\n\n"
        f"{new_lead} As of {updated} on {date_long}, {current_count} {current_noun} "
        f"{current_verb} currently booked. View the booking details and full list with names, booking dates, "
        f"charges, and the last 7 days of activity.\n\n"
        f"{link_lead} {roster_url}\n\n"
        "A booking is not proof of guilt. Status can change at any time. "
        "Montana Blotter is not affiliated with Hill County or the Havre Police Department.\n\n"
        f"{HASHTAGS}"
    )


def _queue_or_publish(
    conn: sqlite3.Connection,
    *,
    caption: str,
    image_url: str,
    roster_url: str,
    roster_date: str,
    publish: bool,
) -> dict[str, Any]:
    dedupe_key = f"facebook:daily-havre-new-bookings:{roster_date}"
    result = queue_post(
        content_type="custom",
        custom_message=caption,
        link_url=roster_url,
        image_url=image_url,
        dedupe_key=dedupe_key,
        enqueue_source="havre_jail_facebook",
        conn=conn,
    )
    conn.commit()
    queue_id = result.get("queue_id")
    if not queue_id:
        return {"ok": False, "error": result.get("error", "queue_post_failed")}

    row = conn.execute(
        "SELECT id, status, facebook_post_id, custom_message, image_url "
        "FROM facebook_post_queue WHERE id = ?",
        (queue_id,),
    ).fetchone()

    if row and row["status"] == "posted":
        return {
            "ok": True,
            "queue_id": queue_id,
            "status": "posted",
            "facebook_post_id": row["facebook_post_id"],
            "dedupe_key": dedupe_key,
        }

    if (
        row
        and row["status"] == "queued"
        and (row["custom_message"] != caption or row["image_url"] != image_url)
    ):
        conn.execute(
            "UPDATE facebook_post_queue SET custom_message = ?, image_url = ?, updated_at = datetime('now') WHERE id = ?",
            (caption, image_url, queue_id),
        )
        conn.commit()

    if not publish:
        return {"ok": True, "queue_id": queue_id, "status": "queued", "dedupe_key": dedupe_key}

    publish_result = publish_queue_item(int(queue_id))
    if publish_result.get("ok"):
        return {
            "ok": True,
            "queue_id": queue_id,
            "status": "posted",
            "facebook_post_id": publish_result.get("facebook_post_id"),
            "dedupe_key": dedupe_key,
        }
    return {
        "ok": False,
        "queue_id": queue_id,
        "status": "failed",
        "error": publish_result.get("error", "publish_failed"),
        "dedupe_key": dedupe_key,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build and queue/publish the daily Hill County (Havre) new-bookings Facebook poster."
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="Build the card and print the caption (default).")
    action.add_argument("--queue", action="store_true", help="Queue the post for later publishing.")
    action.add_argument("--publish", action="store_true", help="Queue and publish immediately.")
    parser.add_argument("--date", help="Roster date (YYYY-MM-DD). Default: latest current Hill County snapshot.")
    parser.add_argument(
        "--allow-stale",
        action="store_true",
        help="Publish the latest current roster even if its date is not today (manual/backfill only).",
    )
    parser.add_argument(
        "--out",
        help=f"Output image path (default: {STATIC_SOCIAL}/<date>-havre-new-bookings.jpg)",
    )
    parser.add_argument(
        "--og-out",
        help=f"Open Graph image path (default: {STATIC_SOCIAL}/havre-roster-og.jpg)",
    )
    args = parser.parse_args(argv)

    publish = bool(args.publish)
    queue_only = bool(args.queue) and not publish
    dry_run = not (publish or queue_only)

    conn = _connect()
    try:
        roster_date = _resolve_roster_date(
            conn, args.date, require_fresh=not args.allow_stale
        )
        new_count, current_count, updated_raw, first_booking_id = _new_booking_stats(
            conn, roster_date
        )
        updated_dt = _parse_ts(updated_raw)
        updated_local = (
            updated_dt.replace(tzinfo=timezone.utc).astimezone(MT)
            if updated_dt
            else datetime.now(MT)
        )

        if new_count == 1 and first_booking_id:
            roster_url = f"{BASE_URL}/booking/{first_booking_id}"
        elif new_count > 1:
            roster_url = f"{BASE_URL}/jail-bookings/hill/new/{roster_date}"
        else:
            roster_url = f"{BASE_URL}/jail-bookings/hill/new"

        out_path = args.out or os.path.join(
            STATIC_SOCIAL, f"{roster_date}-havre-new-bookings.jpg"
        )
        _build_graphic(new_count, current_count, updated_local, roster_date, out_path)
        og_path = args.og_out or os.path.join(STATIC_SOCIAL, "havre-roster-og.jpg")
        _build_og_image(
            current_count,
            updated_local,
            roster_date,
            f"{BASE_URL}/jail-bookings/hill",
            og_path,
        )
        image_url = f"{BASE_URL}/static/social/{os.path.basename(out_path)}"
        og_image_url = f"{BASE_URL}/static/social/{os.path.basename(og_path)}"
        caption = _caption(new_count, current_count, updated_local, roster_date, roster_url)

        if dry_run:
            print(json.dumps({
                "ok": True,
                "date": roster_date,
                "new_bookings": new_count,
                "current_bookings": current_count,
                "updated_local": updated_local.isoformat(),
                "image_path": out_path,
                "image_url": image_url,
                "og_image_path": og_path,
                "og_image_url": og_image_url,
                "roster_url": roster_url,
                "caption": caption,
            }, indent=2))
            return 0

        if not publish:
            result = _queue_or_publish(
                conn,
                caption=caption,
                image_url=image_url,
                roster_url=roster_url,
                roster_date=roster_date,
                publish=False,
            )
        else:
            settings = facebook_publisher.load_facebook_settings(conn)
            if not settings.get("enabled") or not settings.get("page_id") or not settings.get("access_token"):
                print(json.dumps({
                    "ok": False,
                    "error": "facebook_not_configured",
                    "date": roster_date,
                    "new_bookings": new_count,
                    "current_bookings": current_count,
                }, indent=2))
                return 1
            result = _queue_or_publish(
                conn,
                caption=caption,
                image_url=image_url,
                roster_url=roster_url,
                roster_date=roster_date,
                publish=True,
            )

        print(json.dumps({
            "ok": bool(result.get("ok")),
            **result,
            "date": roster_date,
            "new_bookings": new_count,
            "current_bookings": current_count,
            "image_path": out_path,
            "image_url": image_url,
            "og_image_url": og_image_url,
            "roster_url": roster_url,
        }, indent=2))
        return 0 if result.get("ok") else 1
    except SystemExit as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())