#!/usr/bin/env python3
"""
Daily Montana jail-roster summary — Facebook graphic + caption.

Builds a 4:5 (1080x1350) branded card showing the reporting date, the total
number of new bookings, and the top five counties. No names, no mugshots.

Usage:
    python services/publishing/daily_roster_facebook.py --dry-run
    python services/publishing/daily_roster_facebook.py --queue
    python services/publishing/daily_roster_facebook.py --publish

The default action is --dry-run so a human can review the card and caption
before anything reaches the Facebook page. Use --queue to stage the post or
--publish to queue and publish it immediately.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import config
import facebook_publisher
from facebook_publisher import publish_queue_item, queue_post

DB_PATH = config.DB_PATH
BASE_URL = (getattr(config, "BASE_URL", "") or "https://mtblotter.com").rstrip("/")
STATIC_SOCIAL = os.path.normpath(os.path.join(os.path.dirname(__file__), "../../static/social"))

_FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

_NAVY = (18, 29, 54)
_NAVY_LIGHT = (27, 42, 74)
_GOLD = (201, 168, 76)
_WHITE = (255, 255, 255)
_MUTED = (176, 188, 212)
_LINE = (62, 78, 116)

HASHTAGS = "#Montana #MontanaBlotter #JailBookings #PublicSafety"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _resolve_date(conn: sqlite3.Connection, requested: Optional[str]) -> str:
    """Return the latest complete booking date (yesterday by default)."""
    if requested:
        try:
            parsed = datetime.strptime(requested, "%Y-%m-%d").date()
        except ValueError as exc:
            raise SystemExit(f"Invalid --date {requested!r}; use YYYY-MM-DD") from exc
        return parsed.isoformat()

    today = datetime.now(timezone.utc).date()
    # Today's roster is still ingesting, so summarize the last full date.
    row = conn.execute(
        "SELECT MAX(date(booking_at)) AS d FROM jail_bookings WHERE date(booking_at) < ?",
        (today.isoformat(),),
    ).fetchone()
    if row and row["d"]:
        return row["d"]

    row = conn.execute(
        "SELECT MAX(date(COALESCE(booking_at, first_seen_at, created_at))) AS d FROM jail_bookings"
    ).fetchone()
    if row and row["d"]:
        return row["d"]
    raise SystemExit("No jail bookings found to summarize.")


def _stats_for_date(conn: sqlite3.Connection, date_iso: str) -> tuple[int, list[tuple[str, int]]]:
    where = "substr(COALESCE(booking_at, first_seen_at, created_at), 1, 10) = ?"
    total_row = conn.execute(f"SELECT COUNT(*) AS n FROM jail_bookings WHERE {where}", (date_iso,)).fetchone()
    total = int(total_row["n"]) if total_row else 0
    rows = conn.execute(
        f"""
        SELECT county_name, COUNT(*) AS n
        FROM jail_bookings
        WHERE {where}
        GROUP BY county_name
        ORDER BY n DESC, county_name ASC
        LIMIT 5
        """,
        (date_iso,),
    ).fetchall()
    top = [(str(row["county_name"] or "Unknown"), int(row["n"])) for row in rows]
    return total, top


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


def _fit_county_font(draw, text: str, max_width: int):
    from PIL import ImageFont

    size = 36
    font = _font(_FONT_BOLD, size)
    while size > 24 and _text_width(draw, text, font) > max_width:
        size -= 2
        font = _font(_FONT_BOLD, size)
    return font


def _build_graphic(
    total: int,
    top: list[tuple[str, int]],
    date_iso: str,
    out_path: str,
) -> str:
    """Render the 1080x1350 summary card. Returns the absolute path."""
    from PIL import Image, ImageDraw, ImageFont

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    width, height = 1080, 1350
    img = Image.new("RGB", (width, height), _NAVY)
    draw = ImageDraw.Draw(img)

    # Subtle top-right glow panel.
    draw.ellipse([width - 430, -320, width + 160, 420], fill=_NAVY_LIGHT)

    # Brand header.
    draw.rectangle([0, 0, width, 14], fill=_GOLD)
    font_brand = _font(_FONT_BOLD, 30)
    font_kicker = _font(_FONT_REG, 24)
    font_date = _font(_FONT_BOLD, 40)
    font_number = _font(_FONT_BOLD, 250)
    font_label = _font(_FONT_BOLD, 42)
    font_sub = _font(_FONT_REG, 28)
    font_county = _font(_FONT_BOLD, 34)
    font_count = _font(_FONT_BOLD, 40)
    font_rank = _font(_FONT_BOLD, 26)
    font_footer = _font(_FONT_REG, 24)
    font_small = _font(_FONT_REG, 22)

    draw.text((70, 52), "MONTANA BLOTTER", font=font_brand, fill=_GOLD)
    draw.text((width - 70, 58), "DAILY SUMMARY", font=font_small, fill=_MUTED, anchor="ra")

    date_long = datetime.strptime(date_iso, "%Y-%m-%d").strftime("%A, %B %d, %Y").replace(" 0", " ")
    draw.text((70, 116), "JAIL ROSTER SUMMARY", font=font_kicker, fill=_MUTED)
    draw.text((70, 154), date_long, font=font_date, fill=_WHITE)

    draw.rectangle([70, 242, width - 70, 246], fill=_LINE)

    # Headline number.
    draw.text((70, 292), str(total), font=font_number, fill=_WHITE)
    draw.text((70, 604), "NEW BOOKINGS", font=font_label, fill=_GOLD)
    draw.text((70, 664), "Past 24 hours · reporting counties", font=font_sub, fill=_MUTED)

    # Top five counties.
    draw.text((650, 300), "TOP 5 COUNTIES", font=font_label, fill=_GOLD)
    max_count = max((count for _, count in top), default=1)
    y = 372
    for rank, (county, count) in enumerate(top[:5], start=1):
        draw.text((650, y), f"{rank:02d}", font=font_rank, fill=(122, 138, 174))
        county_font = _fit_county_font(draw, county, 280)
        draw.text((720, y - 8), county, font=county_font, fill=_WHITE)
        draw.text((width - 70, y - 4), str(count), font=font_count, fill=_GOLD, anchor="ra")
        bar_w = int(250 * (count / max_count)) if max_count else 0
        draw.rectangle([720, y + 52, 720 + bar_w, y + 60], fill=_GOLD if count == max_count else (88, 106, 146))
        y += 140

    # Footer.
    draw.rectangle([70, 1092, width - 70, 1096], fill=_LINE)
    roster_url = f"{BASE_URL}/jail-bookings?date={date_iso}"
    draw.text((70, 1122), roster_url, font=font_footer, fill=_WHITE)
    draw.text((70, 1174), "A booking is not proof of guilt.", font=font_small, fill=_MUTED)
    draw.text((width - 70, 1174), "Source: county jail rosters", font=font_small, fill=_MUTED, anchor="ra")

    img.save(out_path, "JPEG", quality=92)
    return out_path


def build_caption(
    total: int,
    top: list[tuple[str, int]],
    date_iso: str,
    roster_url: str,
) -> str:
    date_long = datetime.strptime(date_iso, "%Y-%m-%d").strftime("%B %d, %Y").replace(" 0", " ")
    lines = [
        f"Montana Daily Jail Roster Summary — {date_long}",
        "",
        f"{total} new bookings across reporting counties.",
        "",
        "Busiest counties:",
    ]
    lines.extend(f"• {county} — {count}" for county, count in top)
    lines.extend(
        [
            "",
            f"Full daily roster: {roster_url}",
            "",
            "A booking is not proof of guilt.",
            "",
            HASHTAGS,
        ]
    )
    return "\n".join(lines)


def _queue_or_publish(
    conn: sqlite3.Connection,
    *,
    caption: str,
    image_url: str,
    roster_url: str,
    date_iso: str,
    publish: bool,
) -> dict[str, Any]:
    dedupe_key = f"facebook:daily-roster:{date_iso}"
    result = queue_post(
        content_type="custom",
        custom_message=caption,
        link_url=roster_url,
        image_url=image_url,
        dedupe_key=dedupe_key,
        enqueue_source="daily_roster_facebook",
        conn=conn,
    )
    conn.commit()
    queue_id = result.get("queue_id")
    if not queue_id:
        return {"ok": False, "error": result.get("error", "queue_post_failed")}

    if result.get("status") == "posted":
        return {"ok": True, "queue_id": queue_id, "status": "posted", "dedupe_key": dedupe_key}

    # Keep a staged daily card in sync if late corrections change the numbers.
    existing = conn.execute(
        "SELECT status, custom_message, image_url FROM facebook_post_queue WHERE id = ?",
        (queue_id,),
    ).fetchone()
    if (
        existing
        and existing["status"] == "queued"
        and (existing["custom_message"] != caption or existing["image_url"] != image_url)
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
    return {"ok": False, "queue_id": queue_id, "status": "failed", "error": publish_result.get("error")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and queue/publish the daily Montana jail-roster summary.")
    parser.add_argument("--date", help="Reporting date (YYYY-MM-DD). Default: latest complete date before today.")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="Build the card and print the caption (default).")
    action.add_argument("--queue", action="store_true", help="Queue the post for later publishing.")
    action.add_argument("--publish", action="store_true", help="Queue and publish immediately.")
    parser.add_argument("--out", help="Output image path (default: static/social/<date>-daily-jail-roster.jpg)")
    args = parser.parse_args(argv)

    publish = bool(args.publish)
    queue_only = bool(args.queue) and not publish
    dry_run = not (publish or queue_only)

    conn = _connect()
    try:
        date_iso = _resolve_date(conn, args.date)
        total, top = _stats_for_date(conn, date_iso)
        if total == 0:
            print(json.dumps({"ok": False, "error": f"No bookings found for {date_iso}"}, indent=2))
            return 1

        out_path = args.out or os.path.join(STATIC_SOCIAL, f"{date_iso}-daily-jail-roster.jpg")
        _build_graphic(total, top, date_iso, out_path)
        image_url = f"{BASE_URL}/static/social/{os.path.basename(out_path)}"
        roster_url = f"{BASE_URL}/jail-bookings?date={date_iso}"
        caption = build_caption(total, top, date_iso, roster_url)

        payload: dict[str, Any] = {
            "ok": True,
            "date": date_iso,
            "total": total,
            "top_counties": [{"county": c, "bookings": n} for c, n in top],
            "image_path": out_path,
            "image_url": image_url,
            "roster_url": roster_url,
            "caption": caption,
        }

        if dry_run:
            print(json.dumps(payload, indent=2))
            print("\n--- CAPTION ---\n")
            print(caption)
            return 0

        result = _queue_or_publish(
            conn,
            caption=caption,
            image_url=image_url,
            roster_url=roster_url,
            date_iso=date_iso,
            publish=publish,
        )
        payload["queue"] = result
        print(json.dumps(payload, indent=2))
        return 0 if result.get("ok") else 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())