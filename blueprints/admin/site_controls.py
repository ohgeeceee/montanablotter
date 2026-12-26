"""Site content, alert banners, static settings, and B2B partner/listing manager.

This blueprint backs the ``/admin/system/site`` console:

* Site-wide alert banners (missing-person watch, county alerts, maintenance,
  donation drives, general notices) with start/end windows and an active flag.
* Key/value site settings stored in the existing ``app_settings`` table
  (site title, tagline, announcement, SEO defaults, maintenance mode).
* A lightweight B2B partner CRM (bail bondsmen, attorneys, local sponsors)
  and their ad placements.

All writes are POST-only, CSRF-protected by the global admin CSRF hook, and
every SQL statement is parameterized. Secrets are never read from or written
to this module; tokens live in ``app_settings``/env and are masked elsewhere.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from flask import (
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

from db import get_db
from utils.app_settings import _app_setting_bool, _app_setting_text, _save_app_setting

from blueprints.admin import _log_admin_action, admin_bp

DENVER = ZoneInfo("America/Denver")
MT_LABEL = "MT"

# ---------------------------------------------------------------------------
# Settings schema (app_settings.key -> metadata)
# ---------------------------------------------------------------------------

SITE_SETTING_SPECS: dict[str, dict[str, Any]] = {
    "site_title": {
        "label": "Site title",
        "type": "text",
        "max_length": 120,
        "default": "Montana Blotter",
    },
    "site_tagline": {
        "label": "Tagline",
        "type": "text",
        "max_length": 180,
        "default": "Public records, court events, and jail bookings across Montana.",
    },
    "site_announcement": {
        "label": "Announcement text",
        "type": "textarea",
        "max_length": 600,
        "default": "",
    },
    "site_seo_default_title": {
        "label": "SEO default title",
        "type": "text",
        "max_length": 120,
        "default": "Montana Blotter | Public Records & Court Events",
    },
    "site_seo_default_description": {
        "label": "SEO default description",
        "type": "textarea",
        "max_length": 320,
        "default": "",
    },
    "site_default_og_image": {
        "label": "Default OG image path",
        "type": "text",
        "max_length": 500,
        "default": "/static/img/og-default.png",
    },
    "site_contact_email": {
        "label": "Contact email",
        "type": "text",
        "max_length": 120,
        "default": "support@mtblotter.com",
    },
    "site_maintenance_mode": {
        "label": "Maintenance mode",
        "type": "bool",
        "max_length": None,
        "default": False,
    },
    "site_maintenance_until": {
        "label": "Maintenance ends (MT)",
        "type": "datetime",
        "max_length": None,
        "default": "",
    },
}

BANNER_KINDS = {
    "missing_person_watch": "Missing-person watch",
    "county_alert": "County alert",
    "maintenance": "Maintenance notice",
    "donation": "Donation / support",
    "general": "General notice",
}

BANNER_KIND_LABELS = {key: label for key, label in BANNER_KINDS.items()}

PARTNER_TYPES = {
    "bail_bondsman": "Bail bondsman",
    "attorney": "Attorney / defense",
    "sponsor": "Local sponsor",
    "other": "Other partner",
}

PARTNER_STATUSES = {"active": "Active", "pending": "Pending", "inactive": "Inactive"}

PLACEMENT_KINDS = {
    "homepage_hero": "Homepage hero",
    "sidebar": "Sidebar",
    "county_page": "County page",
    "email_footer": "Email footer",
    "social_post": "Social post",
}

PLACEMENT_STATUSES = {"active": "Active", "paused": "Paused", "ended": "Ended"}

MAX_BANNERS = 50
MAX_PARTNERS = 500
MAX_PLACEMENTS = 1000

_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _require_admin(write: bool = False):
    if not current_user.is_authenticated:
        abort(401)
    if not getattr(current_user, "can_access_admin", False):
        abort(403)
    if write and not getattr(current_user, "role", "") in {
        "super_admin",
        "admin",
        "ops",
        "editor",
    }:
        abort(403)


def _ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS site_banners (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL DEFAULT 'general',
            title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            link_url TEXT NOT NULL DEFAULT '',
            link_label TEXT NOT NULL DEFAULT '',
            start_at TEXT,
            end_at TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_site_banners_active ON site_banners (is_active, sort_order)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS b2b_partners (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            partner_type TEXT NOT NULL DEFAULT 'other',
            contact_name TEXT NOT NULL DEFAULT '',
            contact_email TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            website TEXT NOT NULL DEFAULT '',
            tier TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ad_placements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            partner_id INTEGER NOT NULL REFERENCES b2b_partners(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            placement TEXT NOT NULL DEFAULT 'sidebar',
            status TEXT NOT NULL DEFAULT 'active',
            start_at TEXT,
            end_at TEXT,
            fee_cents INTEGER NOT NULL DEFAULT 0,
            creative_url TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ad_placements_partner ON ad_placements (partner_id)")


def _parse_dt(value: str) -> str | None:
    """Parse a form datetime (naive = America/Denver) or ISO string into UTC ISO."""
    raw = (value or "").strip()
    if not raw:
        return None
    if not _ISO_RE.match(raw):
        raise ValueError("Invalid date/time. Use the date and time picker.")
    candidate = raw.replace(" ", "T")
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError("Invalid date/time.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=DENVER)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _format_dt(iso_value: str | None) -> str:
    if not iso_value:
        return "—"
    try:
        parsed = datetime.fromisoformat(iso_value)
    except ValueError:
        return iso_value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    local = parsed.astimezone(DENVER)
    return local.strftime("%b %d, %Y, %I:%M %p %Z")


def _banner_state(banner: dict[str, Any], now: datetime) -> str:
    if not banner["is_active"]:
        return "paused"
    start = banner.get("start_at")
    end = banner.get("end_at")
    if start:
        try:
            if datetime.fromisoformat(start) > now:
                return "scheduled"
        except ValueError:
            pass
    if end:
        try:
            if datetime.fromisoformat(end) <= now:
                return "expired"
        except ValueError:
            pass
    return "active"


def _banner_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["start_at_display"] = _format_dt(item.get("start_at"))
    item["end_at_display"] = _format_dt(item.get("end_at"))
    item["start_at_local"] = _dt_local_input(item.get("start_at"))
    item["end_at_local"] = _dt_local_input(item.get("end_at"))
    item["state"] = _banner_state(item, datetime.now(timezone.utc))
    return item


def _dt_local_input(iso_value: str | None) -> str:
    """ISO UTC instant -> 'YYYY-MM-DDTHH:MM' in America/Denver for form inputs."""
    if not iso_value:
        return ""
    try:
        parsed = datetime.fromisoformat(iso_value)
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(DENVER).strftime("%Y-%m-%dT%H:%M")


def _clean_text(value: str | None, max_length: int) -> str:
    return (value or "").strip()[:max_length]


def _clean_url(value: str | None) -> str:
    raw = (value or "").strip()
    if len(raw) > 500:
        raise ValueError("Link URL is too long.")
    if raw and not re.match(r"^(https?://|/)", raw):
        raise ValueError("Link URL must start with http://, https://, or /")
    return raw


def _read_settings(conn: sqlite3.Connection) -> dict[str, str]:
    settings: dict[str, str] = {}
    for key in SITE_SETTING_SPECS:
        settings[key] = _app_setting_text(key, "", conn=conn)
    return settings


def _save_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    spec = SITE_SETTING_SPECS[key]
    if spec["type"] == "bool":
        normalized = "1" if str(value).strip().lower() in {"1", "true", "yes", "on"} else "0"
        _save_app_setting(conn, key, normalized)
    elif spec["type"] == "datetime":
        _save_app_setting(conn, key, (value or "").strip())
    else:
        _save_app_setting(conn, key, _clean_text(value, int(spec["max_length"] or 1000)))


def _validate_settings_form(form) -> dict[str, str]:
    updates: dict[str, str] = {}
    for key, spec in SITE_SETTING_SPECS.items():
        raw = form.get(key)
        if raw is None and spec["type"] != "bool":
            continue
        if raw is None:
            # Unchecked checkboxes submit nothing: an absent boolean is off.
            updates[key] = "0"
            continue
        if spec["type"] == "bool":
            value = "1" if str(raw).strip().lower() in {"1", "true", "yes", "on"} else "0"
        elif spec["type"] == "datetime":
            # Store the UTC instant; the form is naive MT, and _parse_dt
            # applies the Denver zone.
            value = _parse_dt(raw) or ""
        else:
            value = _clean_text(raw, int(spec["max_length"] or 1000))
        updates[key] = value
    return updates


def _active_banners(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = conn.execute(
        """
        SELECT * FROM site_banners
        WHERE is_active = 1
          AND (start_at IS NULL OR start_at <= ?)
          AND (end_at IS NULL OR end_at > ?)
        ORDER BY sort_order ASC, id DESC
        LIMIT ?
        """,
        (now, now, limit),
    ).fetchall()
    return [_banner_row_to_dict(row) for row in rows]


def maintenance_window_active() -> bool:
    """True when site_maintenance_mode is on and the window has not expired."""
    try:
        conn = get_db()
        try:
            if not _app_setting_bool("site_maintenance_mode", False, conn=conn):
                return False
            until_raw = _app_setting_text("site_maintenance_until", "", conn=conn).strip()
            if not until_raw:
                # An open-ended toggle is rejected by the form, but be defensive:
                # treat a missing expiry as active for 24 hours from the last save.
                updated = conn.execute(
                    "SELECT updated_at FROM app_settings WHERE key = 'site_maintenance_mode'"
                ).fetchone()
                if not updated:
                    return False
                try:
                    started = datetime.fromisoformat(updated["updated_at"])
                except ValueError:
                    return False
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                return datetime.now(timezone.utc) < started + timedelta(hours=24)
            parsed = datetime.fromisoformat(until_raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) < parsed
        finally:
            conn.close()
    except (sqlite3.Error, ValueError):
        return False


def init_app(app) -> None:
    """Register the public banner/settings context (HTML responses only)."""

    @app.context_processor
    def _inject_site_globals():
        if not (request.is_json or request.path.startswith("/admin/api/")):
            try:
                conn = get_db()
                try:
                    banners = _active_banners(conn, limit=3)
                    settings = _read_settings(conn)
                finally:
                    conn.close()
            except sqlite3.Error:
                banners, settings = [], {}
            return {
                "site_banners": [
                    {
                        "kind": b.get("kind", "general"),
                        "title": b.get("title", ""),
                        "body": b.get("body", ""),
                        "link_url": b.get("link_url", ""),
                        "link_label": b.get("link_label", ""),
                    }
                    for b in banners
                ],
                "site_settings": settings,
                "site_maintenance_until": settings.get("site_maintenance_until", ""),
            }
        return {}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@admin_bp.route("/system/site")
@login_required
def admin_site_dashboard():
    _require_admin()
    conn = get_db()
    try:
        _ensure_tables(conn)
        banners = [_banner_row_to_dict(row) for row in conn.execute(
            """
            SELECT * FROM site_banners ORDER BY is_active DESC, sort_order ASC, id DESC
            LIMIT ?
            """,
            (MAX_BANNERS,),
        ).fetchall()]
        partners = [dict(row) for row in conn.execute(
            """
            SELECT p.*,
               (SELECT COUNT(*) FROM ad_placements a WHERE a.partner_id = p.id) AS placement_count,
               (SELECT COUNT(*) FROM ad_placements a
                 WHERE a.partner_id = p.id AND a.status = 'active') AS active_placement_count
              FROM b2b_partners p
             ORDER BY CASE p.status WHEN 'active' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, p.id DESC
             LIMIT ?
            """,
            (MAX_PARTNERS,),
        ).fetchall()]
        placements = []
        for row in conn.execute(
            """
            SELECT a.*, p.name AS partner_name, p.partner_type, p.status AS partner_status
              FROM ad_placements a
              LEFT JOIN b2b_partners p ON p.id = a.partner_id
             ORDER BY a.id DESC
             LIMIT ?
            """,
            (MAX_PLACEMENTS,),
        ).fetchall():
            item = dict(row)
            item["start_at_display"] = _format_dt(item.get("start_at"))
            item["end_at_display"] = _format_dt(item.get("end_at"))
            placements.append(item)
        settings = _read_settings(conn)
        settings_form = dict(settings)
        if settings_form.get("site_maintenance_until"):
            settings_form["site_maintenance_until"] = _dt_local_input(settings_form["site_maintenance_until"])
        counts = {
            "banners": conn.execute("SELECT COUNT(*) FROM site_banners").fetchone()[0],
            "active_banners": conn.execute(
                "SELECT COUNT(*) FROM site_banners WHERE is_active = 1"
            ).fetchone()[0],
            "partners": conn.execute("SELECT COUNT(*) FROM b2b_partners").fetchone()[0],
            "placements": conn.execute("SELECT COUNT(*) FROM ad_placements").fetchone()[0],
        }
    finally:
        conn.close()

    return render_template(
        "admin_site.html",
        banners=banners,
        partners=partners,
        placements=placements,
        settings=settings,
        settings_form=settings_form,
        setting_specs=SITE_SETTING_SPECS,
        banner_kinds=BANNER_KIND_LABELS,
        partner_types=PARTNER_TYPES,
        partner_statuses=PARTNER_STATUSES,
        placement_kinds=PLACEMENT_KINDS,
        placement_statuses=PLACEMENT_STATUSES,
        counts=counts,
        max_banners=MAX_BANNERS,
    )


@admin_bp.route("/system/site/banners", methods=["POST"])
@login_required
def admin_site_banner_create():
    _require_admin(write=True)
    try:
        title = _clean_text(request.form.get("title"), 160)
        if not title:
            raise ValueError("Banner title is required.")
        body = _clean_text(request.form.get("body"), 2000)
        kind = request.form.get("kind") or "general"
        if kind not in BANNER_KINDS:
            raise ValueError("Unknown banner type.")
        link_url = _clean_url(request.form.get("link_url"))
        link_label = _clean_text(request.form.get("link_label"), 80)
        start_at = _parse_dt(request.form.get("start_at") or "")
        end_at = _parse_dt(request.form.get("end_at") or "")
        if start_at and end_at and start_at >= end_at:
            raise ValueError("The banner start time must be before its end time.")
        sort_order = request.form.get("sort_order") or "0"
        try:
            sort_order = max(0, min(100, int(sort_order)))
        except ValueError:
            sort_order = 0
        is_active = 1 if request.form.get("is_active") else 0

        conn = get_db()
        try:
            _ensure_tables(conn)
            cur = conn.execute(
                """
                INSERT INTO site_banners
                    (kind, title, body, link_url, link_label, start_at, end_at,
                     is_active, sort_order, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                """,
                (kind, title, body, link_url, link_label, start_at, end_at, is_active, sort_order),
            )
            banner_id = int(cur.lastrowid or 0)
            _log_admin_action(
                "site.banner_created",
                target_type="site_banner",
                target_id=banner_id,
                metadata={"kind": kind, "title": title[:120]},
                conn=conn,
            )
            conn.commit()
        finally:
            conn.close()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Banner created.", "success")
    return redirect(url_for("admin.admin_site_dashboard") + "#banners")


@admin_bp.route("/system/site/banners/<int:banner_id>/update", methods=["POST"])
@login_required
def admin_site_banner_update(banner_id: int):
    _require_admin(write=True)
    try:
        title = _clean_text(request.form.get("title"), 160)
        if not title:
            raise ValueError("Banner title is required.")
        body = _clean_text(request.form.get("body"), 2000)
        kind = request.form.get("kind") or "general"
        if kind not in BANNER_KINDS:
            raise ValueError("Unknown banner type.")
        link_url = _clean_url(request.form.get("link_url"))
        link_label = _clean_text(request.form.get("link_label"), 80)
        start_at = _parse_dt(request.form.get("start_at") or "")
        end_at = _parse_dt(request.form.get("end_at") or "")
        if start_at and end_at and start_at >= end_at:
            raise ValueError("The banner start time must be before its end time.")
        try:
            sort_order = max(0, min(100, int(request.form.get("sort_order") or "0")))
        except ValueError:
            sort_order = 0
        is_active = 1 if request.form.get("is_active") else 0

        conn = get_db()
        try:
            _ensure_tables(conn)
            cur = conn.execute(
                """
                UPDATE site_banners
                   SET kind = ?, title = ?, body = ?, link_url = ?, link_label = ?,
                       start_at = ?, end_at = ?, is_active = ?, sort_order = ?,
                       updated_at = datetime('now')
                 WHERE id = ?
                """,
                (kind, title, body, link_url, link_label, start_at, end_at, is_active, sort_order, banner_id),
            )
            if cur.rowcount == 0:
                raise ValueError("Banner not found.")
            _log_admin_action(
                "site.banner_updated",
                target_type="site_banner",
                target_id=banner_id,
                metadata={"kind": kind, "title": title[:120]},
                conn=conn,
            )
            conn.commit()
        finally:
            conn.close()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Banner updated.", "success")
    return redirect(url_for("admin.admin_site_dashboard") + "#banners")


@admin_bp.route("/system/site/banners/<int:banner_id>/toggle", methods=["POST"])
@login_required
def admin_site_banner_toggle(banner_id: int):
    _require_admin(write=True)
    conn = get_db()
    try:
        _ensure_tables(conn)
        row = conn.execute("SELECT is_active FROM site_banners WHERE id = ?", (banner_id,)).fetchone()
        if not row:
            flash("Banner not found.", "error")
            return redirect(url_for("admin.admin_site_dashboard") + "#banners")
        new_state = 0 if row["is_active"] else 1
        conn.execute(
            "UPDATE site_banners SET is_active = ?, updated_at = datetime('now') WHERE id = ?",
            (new_state, banner_id),
        )
        _log_admin_action(
            "site.banner_toggled",
            target_type="site_banner",
            target_id=banner_id,
            metadata={"is_active": bool(new_state)},
            conn=conn,
        )
        conn.commit()
    finally:
        conn.close()
    flash("Banner visibility updated.", "success")
    return redirect(url_for("admin.admin_site_dashboard") + "#banners")


@admin_bp.route("/system/site/banners/<int:banner_id>/delete", methods=["POST"])
@login_required
def admin_site_banner_delete(banner_id: int):
    _require_admin(write=True)
    conn = get_db()
    try:
        _ensure_tables(conn)
        conn.execute("DELETE FROM site_banners WHERE id = ?", (banner_id,))
        _log_admin_action(
            "site.banner_deleted",
            target_type="site_banner",
            target_id=banner_id,
            metadata={},
            conn=conn,
        )
        conn.commit()
    finally:
        conn.close()
    flash("Banner deleted.", "success")
    return redirect(url_for("admin.admin_site_dashboard") + "#banners")


@admin_bp.route("/system/site/settings", methods=["POST"])
@login_required
def admin_site_settings_save():
    _require_admin(write=True)
    conn = get_db()
    try:
        _ensure_tables(conn)
        updates = _validate_settings_form(request.form)
        maintenance = updates.get("site_maintenance_mode") == "1"
        until_raw = updates.get("site_maintenance_until", "")
        # Validate every field before writing anything so a rejected form
        # cannot leave half-applied settings behind.
        if maintenance and not until_raw:
            raise ValueError("Maintenance mode requires an end time (MT).")
        if until_raw:
            parsed_until = datetime.fromisoformat(until_raw)
            if maintenance and parsed_until <= datetime.now(timezone.utc):
                raise ValueError("Maintenance end time must be in the future.")
        for key, value in updates.items():
            _save_setting(conn, key, value)
        _log_admin_action(
            "site.settings_updated",
            target_type="app_settings",
            metadata={key: value for key, value in updates.items() if key in {
                "site_title", "site_tagline", "site_announcement", "site_maintenance_mode",
                "site_maintenance_until",
            }},
            conn=conn,
        )
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "error")
    else:
        flash("Site settings saved.", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_site_dashboard") + "#settings")


@admin_bp.route("/system/site/partners", methods=["POST"])
@login_required
def admin_site_partner_create():
    _require_partner_write()
    conn = get_db()
    try:
        _ensure_tables(conn)
        name = _clean_text(request.form.get("name"), 160)
        if not name:
            raise ValueError("Partner name is required.")
        partner_type = request.form.get("partner_type") or "other"
        if partner_type not in PARTNER_TYPES:
            raise ValueError("Unknown partner type.")
        status = request.form.get("status") or "active"
        if status not in PARTNER_STATUSES:
            raise ValueError("Unknown partner status.")
        email = _clean_text(request.form.get("contact_email"), 200)
        if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise ValueError("Contact email looks invalid.")
        cur = conn.execute(
            """
            INSERT INTO b2b_partners
                (name, partner_type, contact_name, contact_email, phone, website,
                 tier, status, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
            """,
            (
                name,
                partner_type,
                _clean_text(request.form.get("contact_name"), 120),
                email,
                _clean_text(request.form.get("phone"), 60),
                _clean_url(request.form.get("website")),
                _clean_text(request.form.get("tier"), 60),
                status,
                _clean_text(request.form.get("notes"), 4000),
            ),
        )
        partner_id = int(cur.lastrowid or 0)
        _log_admin_action(
            "site.partner_created",
            target_type="b2b_partner",
            target_id=partner_id,
            metadata={"name": name[:120], "type": partner_type},
            conn=conn,
        )
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "error")
    else:
        flash("Partner added.", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_site_dashboard") + "#partners")


@admin_bp.route("/system/site/partners/<int:partner_id>/update", methods=["POST"])
@login_required
def admin_site_partner_update(partner_id: int):
    _require_partner_write()
    conn = get_db()
    try:
        _ensure_tables(conn)
        name = _clean_text(request.form.get("name"), 160)
        if not name:
            raise ValueError("Partner name is required.")
        partner_type = request.form.get("partner_type") or "other"
        if partner_type not in PARTNER_TYPES:
            raise ValueError("Unknown partner type.")
        status = request.form.get("status") or "active"
        if status not in PARTNER_STATUSES:
            raise ValueError("Unknown partner status.")
        email = _clean_text(request.form.get("contact_email"), 200)
        if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise ValueError("Contact email looks invalid.")
        cur = conn.execute(
            """
            UPDATE b2b_partners
               SET name = ?, partner_type = ?, contact_name = ?, contact_email = ?,
                   phone = ?, website = ?, tier = ?, status = ?, notes = ?,
                   updated_at = datetime('now')
             WHERE id = ?
            """,
            (
                name,
                partner_type,
                _clean_text(request.form.get("contact_name"), 120),
                email,
                _clean_text(request.form.get("phone"), 60),
                _clean_url(request.form.get("website")),
                _clean_text(request.form.get("tier"), 60),
                status,
                _clean_text(request.form.get("notes"), 4000),
                partner_id,
            ),
        )
        if cur.rowcount == 0:
            raise ValueError("Partner not found.")
        _log_admin_action(
            "site.partner_updated",
            target_type="b2b_partner",
            target_id=partner_id,
            metadata={"name": name[:120]},
            conn=conn,
        )
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "error")
    else:
        flash("Partner updated.", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_site_dashboard") + "#partners")


@admin_bp.route("/system/site/partners/<int:partner_id>/delete", methods=["POST"])
@login_required
def admin_site_partner_delete(partner_id: int):
    _require_partner_write()
    conn = get_db()
    try:
        _ensure_tables(conn)
        conn.execute("DELETE FROM ad_placements WHERE partner_id = ?", (partner_id,))
        conn.execute("DELETE FROM b2b_partners WHERE id = ?", (partner_id,))
        _log_admin_action(
            "site.partner_deleted",
            target_type="b2b_partner",
            target_id=partner_id,
            metadata={},
            conn=conn,
        )
        conn.commit()
    finally:
        conn.close()
    flash("Partner and its placements deleted.", "success")
    return redirect(url_for("admin.admin_site_dashboard") + "#partners")


@admin_bp.route("/system/site/placements", methods=["POST"])
@login_required
def admin_site_placement_create():
    _require_partner_write()
    conn = get_db()
    try:
        _ensure_tables(conn)
        partner_id = request.form.get("partner_id") or ""
        try:
            partner_id = int(partner_id)
        except ValueError as exc:
            raise ValueError("Choose a partner.") from exc
        partner = conn.execute("SELECT id, name, status FROM b2b_partners WHERE id = ?", (partner_id,)).fetchone()
        if not partner:
            raise ValueError("Partner not found.")
        if partner["status"] != "active":
            raise ValueError("That partner is not active, so it cannot carry a placement.")
        title = _clean_text(request.form.get("title"), 160)
        if not title:
            raise ValueError("Placement title is required.")
        placement = request.form.get("placement") or "sidebar"
        if placement not in PLACEMENT_KINDS:
            raise ValueError("Unknown placement type.")
        status = request.form.get("status") or "active"
        if status not in PLACEMENT_STATUSES:
            raise ValueError("Unknown placement status.")
        start_at = _parse_dt(request.form.get("start_at") or "")
        end_at = _parse_dt(request.form.get("end_at") or "")
        if start_at and end_at and start_at >= end_at:
            raise ValueError("The placement start time must be before its end time.")
        try:
            fee_cents = max(0, min(100_000_000, int(request.form.get("fee_cents") or "0")))
        except ValueError as exc:
            raise ValueError("Fee must be a whole number of cents.") from exc
        cur = conn.execute(
            """
            INSERT INTO ad_placements
                (partner_id, title, placement, status, start_at, end_at, fee_cents,
                 creative_url, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
            """,
            (
                partner_id,
                title,
                placement,
                status,
                start_at,
                end_at,
                fee_cents,
                _clean_url(request.form.get("creative_url")),
                _clean_text(request.form.get("notes"), 2000),
            ),
        )
        placement_id = int(cur.lastrowid or 0)
        _log_admin_action(
            "site.placement_created",
            target_type="ad_placement",
            target_id=placement_id,
            metadata={"partner_id": partner_id, "title": title[:120]},
            conn=conn,
        )
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "error")
    else:
        flash("Ad placement added.", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_site_dashboard") + "#placements")


@admin_bp.route("/system/site/placements/<int:placement_id>/status", methods=["POST"])
@login_required
def admin_site_placement_status(placement_id: int):
    _require_partner_write()
    conn = get_db()
    try:
        _ensure_tables(conn)
        row = conn.execute("SELECT status FROM ad_placements WHERE id = ?", (placement_id,)).fetchone()
        if not row:
            raise ValueError("Placement not found.")
        new_status = "paused" if row["status"] == "active" else "active"
        if request.form.get("status") in PLACEMENT_STATUSES:
            new_status = request.form.get("status")
        conn.execute(
            "UPDATE ad_placements SET status = ?, updated_at = datetime('now') WHERE id = ?",
            (new_status, placement_id),
        )
        _log_admin_action(
            "site.placement_status_updated",
            target_type="ad_placement",
            target_id=placement_id,
            metadata={"status": new_status},
            conn=conn,
        )
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "error")
    else:
        flash("Placement updated.", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.admin_site_dashboard") + "#placements")


@admin_bp.route("/system/site/placements/<int:placement_id>/delete", methods=["POST"])
@login_required
def admin_site_placement_delete(placement_id: int):
    _require_partner_write()
    conn = get_db()
    try:
        _ensure_tables(conn)
        conn.execute("DELETE FROM ad_placements WHERE id = ?", (placement_id,))
        _log_admin_action(
            "site.placement_deleted",
            target_type="ad_placement",
            target_id=placement_id,
            metadata={},
            conn=conn,
        )
        conn.commit()
    finally:
        conn.close()
    flash("Placement deleted.", "success")
    return redirect(url_for("admin.admin_site_dashboard") + "#placements")


# ---------------------------------------------------------------------------
# CSV export for outreach / placement handoffs
# ---------------------------------------------------------------------------


@admin_bp.route("/system/site/partners/export.csv")
@login_required
def admin_site_partners_export():
    _require_admin()
    conn = get_db()
    try:
        _ensure_tables(conn)
        rows = conn.execute(
            """
            SELECT p.id, p.name, p.partner_type, p.contact_name, p.contact_email,
                   p.phone, p.website, p.tier, p.status, p.notes, p.created_at,
                   (SELECT COUNT(*) FROM ad_placements a WHERE a.partner_id = p.id) AS placement_count
              FROM b2b_partners p
             ORDER BY p.id DESC
            """
        ).fetchall()
    finally:
        conn.close()

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "id", "name", "partner_type", "contact_name", "contact_email", "phone",
        "website", "tier", "status", "notes", "created_at", "placement_count",
    ])
    for row in rows:
        writer.writerow([row.get(key) for key in (
            "id", "name", "partner_type", "contact_name", "contact_email", "phone",
            "website", "tier", "status", "notes", "created_at", "placement_count",
        )])
    from flask import Response

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="mtblotter-b2b-partners.csv"'},
    )


def _require_partner_write() -> None:
    _require_admin(write=True)
