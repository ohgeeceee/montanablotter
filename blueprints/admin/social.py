"""Facebook poster control + Meta Pixel / Conversions API status.

Routes (all under ``/admin``):
  GET  /content/social/poster         dashboard, today's preview, queue status
  POST /content/social/poster         action=preview | publish (+ confirm)
  POST /content/social/meta           save Meta Pixel / CAPI toggles
  GET  /content/social/recap.csv      daily recap stats as CSV
  GET  /admin/api/social/preview      JSON preview for machine clients

The daily preview is built from rows in the ``posts`` table created during
America/Denver's calendar day. Publishing queues a *custom* post and immediately
publishes it through the existing ``facebook_publisher`` pipeline — the same
code path the cron worker uses — so there is no second implementation.
"""

from __future__ import annotations

import csv
import io
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from flask import (
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
    Response,
)
from flask_login import current_user, login_required

import facebook_publisher as fb
from db import get_db
from utils.app_settings import _app_setting_bool, _app_setting_text, _save_app_setting

from blueprints.admin import _log_admin_action, admin_bp

DENVER = ZoneInfo("America/Denver")
MAX_PREVIEW_CHARS = 2200
DEFAULT_BASE_URL = "https://mtblotter.com"

META_SETTING_KEYS = (
    "meta_pixel_enabled",
    "meta_capi_enabled",
    "meta_mode",
    "meta_pixel_id",
    "meta_capi_endpoint",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_admin():
    if not current_user.is_authenticated:
        abort(401)
    if not getattr(current_user, "can_access_admin", False):
        abort(403)


def _denver_day_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(DENVER)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _utc_sql(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_count(n: int) -> str:
    return f"{int(n):,}"


def _truncate(text: str | None, limit: int) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


def _build_preview(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, Any]:
    start_utc, end_utc = _denver_day_bounds(now)
    start_sql = _utc_sql(start_utc)
    end_sql = _utc_sql(end_utc)

    total = conn.execute(
        "SELECT COUNT(*) FROM posts WHERE created_at >= ? AND created_at < ?",
        (start_sql, end_sql),
    ).fetchone()[0]
    counties = [
        {"county": row[0] or "Unspecified", "count": int(row[1])}
        for row in conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(county), ''), 'Unspecified') AS county, COUNT(*) AS n
              FROM posts
             WHERE created_at >= ? AND created_at < ?
             GROUP BY county
             ORDER BY n DESC, county ASC
             LIMIT 6
            """,
            (start_sql, end_sql),
        ).fetchall()
    ]
    types = [
        {"type": row[0] or 'Unspecified', "count": int(row[1])}
        for row in conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(incident_type), ''), 'Unspecified') AS itype, COUNT(*) AS n
              FROM posts
             WHERE created_at >= ? AND created_at < ?
             GROUP BY itype
             ORDER BY n DESC, itype ASC
             LIMIT 5
            """,
            (start_sql, end_sql),
        ).fetchall()
    ]
    latest = conn.execute(
        """
        SELECT title, summary, county, incident_date
          FROM posts
         WHERE created_at >= ? AND created_at < ?
         ORDER BY created_at DESC, id DESC
         LIMIT 1
        """,
        (start_sql, end_sql),
    ).fetchone()

    county_names = len({item["county"] for item in counties})
    preview_date = start_utc.astimezone(DENVER).strftime("%B %d, %Y").replace(f" {start_utc.astimezone(DENVER).day:02d}", f" {start_utc.astimezone(DENVER).day}")

    lines = [
        f"Montana Blotter — daily public-safety snapshot, {preview_date}",
        "",
        f"{_fmt_count(total)} new record{'s' if total != 1 else ''} across {_fmt_count(county_names)} county{'ies' if county_names != 1 else ''}.",
    ]
    if counties:
        lines.append("Top counties: " + "; ".join(f"{item['county']} ({_fmt_count(item['count'])})" for item in counties[:4]) + ".")
    if types:
        lines.append("Top incident types: " + "; ".join(f"{item['type']} ({_fmt_count(item['count'])})" for item in types[:3]) + ".")
    if latest:
        headline = _truncate(latest["title"] or latest["county"] or "New record", 160)
        lines.append(f"Latest: {headline}")
        if latest["summary"]:
            lines.append(_truncate(latest["summary"], 280))
    lines.extend([
        "",
        f"Full feed: {DEFAULT_BASE_URL}/",
        "#Montana #PublicRecords #JailBookings #CourtEvents",
    ])
    text = "\n".join(lines)
    if len(text) > MAX_PREVIEW_CHARS:
        text = text[: MAX_PREVIEW_CHARS - 1].rstrip() + "…"

    return {
        "text": text,
        "total": int(total),
        "county_count": int(county_names),
        "counties": counties,
        "types": types,
        "latest": dict(latest) if latest else None,
        "start_utc": start_utc.isoformat(),
        "end_utc": end_utc.isoformat(),
        "date_label": preview_date,
        "char_count": len(text),
    }


def _fb_settings_public() -> dict[str, Any]:
    """Facebook settings with the access token removed / masked."""
    settings = fb.load_facebook_settings()
    token = settings.get("access_token") or ""
    return {
        "enabled": bool(settings.get("enabled")),
        "auto_enqueue_enabled": bool(settings.get("auto_enqueue_enabled")),
        "auto_publish_enabled": bool(settings.get("auto_publish_enabled")),
        "max_per_run": int(settings.get("max_per_run") or 3),
        "page_id_masked": ("…" + token[-4:]) if len(token) >= 8 else ("configured" if token else ""),
        "token_configured": bool(token),
        "template_configured": bool((settings.get("template") or "").strip()),
    }


def _queue_stats(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, COUNT(*) FROM facebook_post_queue GROUP BY status"
    ).fetchall()
    stats = {"queued": 0, "processing": 0, "posted": 0, "failed": 0, "deleted": 0, "total": 0}
    for status, count in rows:
        key = status if status in stats else "total"
        stats[key] = stats.get(key, 0) + int(count)
        stats["total"] = stats.get("total", 0) + int(count)
    return stats


def _last_post(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, status, content_type, custom_message, facebook_post_id, posted_at, last_error, updated_at
          FROM facebook_post_queue
         WHERE facebook_post_id IS NOT NULL AND posted_at IS NOT NULL
         ORDER BY posted_at DESC, id DESC
         LIMIT 1
        """
    ).fetchone()
    return dict(row) if row else None


def _recent_queue(conn: sqlite3.Connection, limit: int = 8) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT id, status, content_type, enqueue_source, custom_message, last_error,
                   attempts, created_at, posted_at
              FROM facebook_post_queue
             ORDER BY id DESC
             LIMIT ?
            """,
            (limit,),
        ).fetchall()
    ]


def _meta_public(conn: sqlite3.Connection) -> dict[str, Any]:
    token = (os.getenv("META_CAPI_ACCESS_TOKEN") or "").strip()
    endpoint_env = (os.getenv("META_CAPI_ENDPOINT") or "").strip()
    pixel_env = (os.getenv("META_PIXEL_ID") or "").strip()
    settings = {key: _app_setting_text(key, "", conn=conn) for key in META_SETTING_KEYS}
    # A pixel id / endpoint from settings wins; otherwise fall back to env.
    pixel_id = settings.get("meta_pixel_id") or pixel_env
    endpoint = settings.get("meta_capi_endpoint") or endpoint_env
    return {
        "pixel_enabled": _app_setting_bool("meta_pixel_enabled", bool(pixel_env), conn=conn),
        "capi_enabled": _app_setting_bool("meta_capi_enabled", bool(endpoint_env or token), conn=conn),
        "mode": settings.get("meta_mode") or ("production" if pixel_env else "test"),
        "pixel_id": pixel_id,
        "endpoint": endpoint,
        "token_configured": bool(token),
        "token_masked": ("…" + token[-4:]) if len(token) >= 8 else "",
        "source": "database" if settings.get("meta_pixel_id") or settings.get("meta_capi_endpoint") else "environment",
    }


def _recap_rows(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict[str, Any]]:
    start_utc, end_utc = _denver_day_bounds(now)
    start_sql, end_sql = _utc_sql(start_utc), _utc_sql(end_utc)
    rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(TRIM(county), ''), 'Unspecified') AS county, COUNT(*) AS n
          FROM posts
         WHERE created_at >= ? AND created_at < ?
         GROUP BY county
         ORDER BY n DESC, county ASC
        """,
        (start_sql, end_sql),
    ).fetchall()
    return [{"county": row[0], "records": int(row[1])} for row in rows]


def _platform_recap_rows(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict[str, Any]]:
    """Daily Instagram / TikTok / Facebook platform activity.

    social_posts_log and social_share_log both record platform/status pairs.
    We union the two so a share-only action still appears in the recap.
    """
    start_utc, end_utc = _denver_day_bounds(now)
    start_sql, end_sql = _utc_sql(start_utc), _utc_sql(end_utc)
    rows = conn.execute(
        """
        SELECT platform, status, COUNT(*) AS n
          FROM (
              SELECT platform, status, created_at AS occurred_at
                FROM social_posts_log
               WHERE created_at >= ? AND created_at < ?
              UNION ALL
              SELECT platform, status, completed_at AS occurred_at
                FROM social_share_log
               WHERE completed_at IS NOT NULL
                 AND completed_at >= ? AND completed_at < ?
          )
         GROUP BY platform, status
         ORDER BY platform ASC, status ASC, n DESC
        """,
        (start_sql, end_sql, start_sql, end_sql),
    ).fetchall()
    return [
        {"platform": row[0] or "unknown", "status": row[1] or "unknown", "count": int(row[2])}
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@admin_bp.route("/content/social/poster")
@login_required
def admin_social_poster():
    _require_admin()
    conn = get_db()
    try:
        preview = _build_preview(conn)
        meta = _meta_public(conn)
        context = {
            "fb": _fb_settings_public(),
            "queue": _queue_stats(conn),
            "last_post": _last_post(conn),
            "recent_queue": _recent_queue(conn),
            "meta": meta,
            "preview": preview,
            "recap": _recap_rows(conn),
            "platform_recap": _platform_recap_rows(conn),
            "base_url": request.host_url.rstrip("/"),
        }
    finally:
        conn.close()
    return render_template("admin_social_poster.html", **context)


@admin_bp.route("/content/social/poster", methods=["POST"])
@login_required
def admin_social_poster_action():
    _require_admin()
    action = (request.form.get("action") or "").strip()
    conn = get_db()
    try:
        if action == "meta":
            updates = {
                "meta_pixel_enabled": "1" if request.form.get("meta_pixel_enabled") else "0",
                "meta_capi_enabled": "1" if request.form.get("meta_capi_enabled") else "0",
                "meta_mode": request.form.get("meta_mode") or "test",
                "meta_pixel_id": (request.form.get("meta_pixel_id") or "").strip()[:100],
                "meta_capi_endpoint": (request.form.get("meta_capi_endpoint") or "").strip()[:500],
            }
            if updates["meta_mode"] not in {"test", "production"}:
                raise ValueError("Meta mode must be test or production.")
            for key, value in updates.items():
                _save_app_setting(conn, key, value)
            _log_admin_action(
                "social.meta_settings_updated",
                target_type="app_settings",
                metadata={"keys": list(updates), "mode": updates["meta_mode"]},
                conn=conn,
            )
            conn.commit()
            flash("Meta Pixel / CAPI settings saved.", "success")
            return redirect(url_for("admin.admin_social_poster") + "#meta")

        if action not in {"preview", "publish"}:
            raise ValueError("Unknown action.")

        preview = _build_preview(conn)
        if action == "preview":
            flash("Dry run: no post was published.", "warning")
            return render_template("admin_social_poster.html", **_poster_context(conn, preview=preview))

        if request.form.get("confirm") != "yes":
            raise ValueError("Publish confirmation required.")
        if preview["total"] == 0:
            raise ValueError("No posts were created today in America/Denver, so there is nothing to publish.")

        result = fb.queue_post(
            content_type="custom",
            custom_message=preview["text"],
            link_url=DEFAULT_BASE_URL + "/",
            enqueue_source="admin_poster",
            created_by_user_id=int(current_user.id),
        )
        if not result.get("ok"):
            raise ValueError(f"Could not queue the post: {result.get('error')}")
        queue_id = int(result.get("queue_id") or 0)
        published = fb.publish_queue_item(queue_id) if queue_id else {"ok": False, "error": "missing_queue_id"}
        if not published.get("ok"):
            _log_admin_action(
                "social.publish_failed",
                target_type="facebook_queue",
                target_id=queue_id,
                metadata={"error": str(published.get("error"))[:500]},
                conn=conn,
            )
            conn.commit()
            raise ValueError(f"Publish failed: {published.get('error')}")
        _log_admin_action(
            "social.published",
            target_type="facebook_queue",
            target_id=queue_id,
            metadata={"facebook_post_id": published.get("facebook_post_id"), "chars": preview["char_count"]},
            conn=conn,
        )
        conn.commit()
        flash(f"Published to Facebook (post id {published.get('facebook_post_id')}).", "success")
        return redirect(url_for("admin.admin_social_poster") + "#status")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "error")
        return render_template("admin_social_poster.html", **_poster_context(conn, preview=_build_preview(conn)))
    finally:
        conn.close()


def _poster_context(conn: sqlite3.Connection, preview: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "fb": _fb_settings_public(),
        "queue": _queue_stats(conn),
        "last_post": _last_post(conn),
        "recent_queue": _recent_queue(conn),
        "meta": _meta_public(conn),
        "preview": preview or _build_preview(conn),
        "recap": _recap_rows(conn),
        "platform_recap": _platform_recap_rows(conn),
        "base_url": request.host_url.rstrip("/"),
    }


@admin_bp.route("/content/social/recap.csv")
@login_required
def admin_social_recap_csv():
    _require_admin()
    conn = get_db()
    try:
        rows = _recap_rows(conn)
    finally:
        conn.close()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["county", "records"])
    for row in rows:
        writer.writerow([row["county"], row["records"]])
    from flask import Response

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="mtblotter-social-recap.csv"'},
    )


@admin_bp.route("/content/social/platform-recap.csv")
@login_required
def admin_social_platform_recap_csv():
    _require_admin()
    conn = get_db()
    try:
        rows = _platform_recap_rows(conn)
    finally:
        conn.close()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["platform", "status", "count"])
    for row in rows:
        writer.writerow([row["platform"], row["status"], row["count"]])
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="mtblotter-social-platform-recap.csv"'},
    )


@admin_bp.route("/api/social/platform-recap.csv")
@login_required
def admin_api_social_platform_recap_csv():
    _require_admin()
    conn = get_db()
    try:
        rows = _platform_recap_rows(conn)
    finally:
        conn.close()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["platform", "status", "count"])
    for row in rows:
        writer.writerow([row["platform"], row["status"], row["count"]])
    return Response(buffer.getvalue(), mimetype="text/csv")


@admin_bp.route("/api/social/preview")
@login_required
def admin_api_social_preview():
    _require_admin()
    conn = get_db()
    try:
        payload = _build_preview(conn)
        payload["meta"] = _meta_public(conn)
        payload["queue"] = _queue_stats(conn)
    finally:
        conn.close()
    return jsonify(payload)


@admin_bp.route("/api/social/recap.csv")
@login_required
def admin_api_social_recap_csv():
    _require_admin()
    conn = get_db()
    try:
        rows = _recap_rows(conn)
    finally:
        conn.close()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["county", "records"])
    for row in rows:
        writer.writerow([row["county"], row["records"]])
    from flask import Response

    return Response(buffer.getvalue(), mimetype="text/csv")
