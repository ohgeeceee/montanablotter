"""Integration tests for the Part 2 admin modules: support triage, social/Meta,
site controls/B2B, and system health/backups.

Runs against a throwaway SQLite database built by init_db, same isolation
pattern as the existing admin tests. All writes are POSTs with a valid CSRF
token because the global admin CSRF hook is active in testing too.
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

import app as app_module
import config
import init_db


class AdminPart2ModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-admin-part2-", suffix=".db")
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config["TESTING"] = True

        bootstrap = sqlite3.connect(self.db_path)
        bootstrap.execute(
            """
            CREATE TABLE IF NOT EXISTS subscribers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                counties TEXT DEFAULT '',
                token TEXT NOT NULL,
                active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        bootstrap.commit()
        bootstrap.close()

        init_db.init_database()
        init_db.migrate()
        self.admin_user_id = self._create_admin_user()
        self._set_setting("site_title", "Test Blotter")

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    # -- helpers -----------------------------------------------------------

    def _create_admin_user(self, role: str = "ops") -> int:
        conn = app_module.get_db()
        cursor = conn.execute(
            """
            INSERT INTO users (username, password, email, role, is_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            (f"part2-{role}", "not-used-in-tests", f"{role}@example.com", role, 1),
        )
        conn.commit()
        user_id = int(cursor.lastrowid)
        conn.close()
        return user_id

    def _login(self, client, user_id: int | None = None) -> None:
        with client.session_transaction() as session:
            session["_user_id"] = str(user_id or self.admin_user_id)
            session["_fresh"] = True
            session["_csrf_token"] = "test-csrf-token"

    def _csrf(self, client) -> str:
        with client.session_transaction() as session:
            return session.get("_csrf_token", "test-csrf-token")

    def _post(self, client, url: str, data: dict | None = None):
        payload = {"csrf_token": self._csrf(client)}
        payload.update(data or {})
        return client.post(url, data=payload, follow_redirects=True)

    def _set_setting(self, key: str, value: str) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, datetime('now'))
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value),
        )
        conn.commit()
        conn.close()

    def _get_setting(self, key: str) -> str | None:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def _create_ticket(self, raw: str = "Hello, I need help with a record.", status: str = "pending_review") -> int:
        import support_triage

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        support_triage.ensure_support_tickets(conn)
        cursor = conn.execute(
            """
            INSERT INTO support_tickets
                (created_at, channel, sender_handle, category, urgency, summary, raw_message,
                 status, reviewed_by, reviewed_at, resolved_at, discord_notified_at)
            VALUES (datetime('now'), 'email', 'caller@example.com', 'general_faq', 'low', ?, ?, ?,
                    NULL, NULL, NULL, NULL)
            """,
            ("Test ticket summary", raw, status),
        )
        conn.commit()
        ticket_id = int(cursor.lastrowid)
        conn.close()
        return ticket_id

    # -- support triage ----------------------------------------------------

    def test_support_list_renders_and_tabs_work(self) -> None:
        self._create_ticket()
        client = app_module.app.test_client()
        self._login(client)

        response = client.get("/admin/support")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Support Tickets", html)
        self.assertIn("Pending review", html)
        self.assertIn("caller@example.com", html)

        approved = client.get("/admin/support?status=approved")
        self.assertEqual(approved.status_code, 200)
        self.assertIn("No tickets in this view", approved.get_data(as_text=True))

    def test_support_detail_escapes_user_content_and_shows_actions(self) -> None:
        marker = "<script>alert('xss')</script>"
        ticket_id = self._create_ticket(raw=marker)
        client = app_module.app.test_client()
        self._login(client)

        response = client.get(f"/admin/support/{ticket_id}")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertNotIn("<script>alert('xss')</script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("Matched record", html)
        self.assertIn("Re-send Discord notification", html)
        self.assertIn("Record Removal Confirmed", html)

    def test_support_status_and_note_update_and_audit(self) -> None:
        ticket_id = self._create_ticket()
        client = app_module.app.test_client()
        self._login(client)

        response = self._post(
            client,
            f"/admin/support/{ticket_id}/status",
            {"status": "resolved", "note": "Verified with the county."},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("marked resolved", response.get_data(as_text=True))

        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            "SELECT status, reviewed_by, resolved_at, reviewed_at FROM support_tickets WHERE id = ?",
            (ticket_id,),
        ).fetchone()
        notes = conn.execute(
            "SELECT author, body FROM support_ticket_notes WHERE ticket_id = ? ORDER BY id",
            (ticket_id,),
        ).fetchall()
        audit = conn.execute(
            "SELECT action, target_type FROM audit_logs WHERE target_type = 'support_ticket' AND target_id = ? ORDER BY id DESC LIMIT 1",
            (ticket_id,),
        ).fetchone()
        conn.close()

        self.assertEqual(row[0], "resolved")
        self.assertEqual(row[1], "part2-ops")
        self.assertIsNotNone(row[2])
        self.assertEqual(notes, [("part2-ops", "Verified with the county.")])
        self.assertEqual(audit, ("support.status_changed", "support_ticket"))

    def test_support_resend_discord_uses_ticket_payload(self) -> None:
        import support_triage

        ticket_id = self._create_ticket()
        calls: list[dict] = []

        def fake_post_discord(ticket: dict) -> bool:
            calls.append(ticket)
            return True

        original = support_triage.post_discord
        support_triage.post_discord = fake_post_discord
        try:
            client = app_module.app.test_client()
            self._login(client)
            response = self._post(client, f"/admin/support/{ticket_id}/resend-discord")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Discord notification re-sent", response.get_data(as_text=True))
        finally:
            support_triage.post_discord = original

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["id"], ticket_id)
        conn = sqlite3.connect(self.db_path)
        notified = conn.execute(
            "SELECT discord_notified_at FROM support_tickets WHERE id = ?", (ticket_id,)
        ).fetchone()[0]
        conn.close()
        self.assertIsNotNone(notified)

    # -- site controls -----------------------------------------------------

    def test_site_dashboard_and_banner_crud(self) -> None:
        client = app_module.app.test_client()
        self._login(client)

        response = client.get("/admin/system/site")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Site, Banners &amp; B2B", html)
        self.assertIn("Site banners", html)

        created = self._post(
            client,
            "/admin/system/site/banners",
            {
                "kind": "county_alert",
                "title": "Hill County alert",
                "body": "Testing the banner",
                "link_url": "/missing-persons",
                "link_label": "View",
                "start_at": "",
                "end_at": "",
                "is_active": "1",
                "sort_order": "0",
            },
        )
        self.assertEqual(created.status_code, 200)
        self.assertIn("Banner created.", created.get_data(as_text=True))

        conn = sqlite3.connect(self.db_path)
        banner = conn.execute(
            "SELECT id, kind, title, body, is_active FROM site_banners ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(banner)
        self.assertEqual(banner[1:], ("county_alert", "Hill County alert", "Testing the banner", 1))
        banner_id = banner[0]

        toggled = self._post(client, f"/admin/system/site/banners/{banner_id}/toggle")
        self.assertEqual(toggled.status_code, 200)
        conn = sqlite3.connect(self.db_path)
        active = conn.execute("SELECT is_active FROM site_banners WHERE id = ?", (banner_id,)).fetchone()[0]
        conn.close()
        self.assertEqual(active, 0)

        deleted = self._post(client, f"/admin/system/site/banners/{banner_id}/delete")
        self.assertEqual(deleted.status_code, 200)
        conn = sqlite3.connect(self.db_path)
        remaining = conn.execute("SELECT COUNT(*) FROM site_banners WHERE id = ?", (banner_id,)).fetchone()[0]
        conn.close()
        self.assertEqual(remaining, 0)

    def test_site_settings_update_and_maintenance_requires_end_time(self) -> None:
        client = app_module.app.test_client()
        self._login(client)

        response = self._post(
            client,
            "/admin/system/site/settings",
            {
                "site_title": "Updated Blotter",
                "site_tagline": "Public records across Montana.",
                "site_maintenance_mode": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Maintenance mode requires an end time", response.get_data(as_text=True))
        # The rejected form must not partially apply either setting.
        self.assertEqual(self._get_setting("site_title"), "Test Blotter")

        future = "2099-01-01T12:00"
        response = self._post(
            client,
            "/admin/system/site/settings",
            {
                "site_title": "Updated Blotter",
                "site_maintenance_mode": "1",
                "site_maintenance_until": future,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Site settings saved.", response.get_data(as_text=True))
        self.assertEqual(self._get_setting("site_maintenance_mode"), "1")
        self.assertTrue(self._get_setting("site_maintenance_until"))

    def test_partner_and_placement_crud(self) -> None:
        client = app_module.app.test_client()
        self._login(client)

        created = self._post(
            client,
            "/admin/system/site/partners",
            {
                "name": "Test Bail Bonds",
                "partner_type": "bail_bondsman",
                "contact_name": "Jane Doe",
                "contact_email": "jane@example.com",
                "phone": "406-555-0100",
                "website": "https://example.com",
                "tier": "Gold",
                "status": "active",
                "notes": "Test partner",
            },
        )
        self.assertEqual(created.status_code, 200)
        conn = sqlite3.connect(self.db_path)
        partner_id = conn.execute("SELECT id FROM b2b_partners ORDER BY id DESC LIMIT 1").fetchone()[0]
        conn.close()

        placement = self._post(
            client,
            "/admin/system/site/placements",
            {
                "partner_id": str(partner_id),
                "title": "Homepage hero",
                "placement": "homepage_hero",
                "status": "active",
                "fee_cents": "2500",
            },
        )
        self.assertEqual(placement.status_code, 200)
        self.assertIn("Ad placement added.", placement.get_data(as_text=True))

        conn = sqlite3.connect(self.db_path)
        placement_id = conn.execute("SELECT id FROM ad_placements ORDER BY id DESC LIMIT 1").fetchone()[0]
        conn.close()
        toggled = self._post(client, f"/admin/system/site/placements/{placement_id}/status")
        self.assertEqual(toggled.status_code, 200)
        conn = sqlite3.connect(self.db_path)
        status = conn.execute("SELECT status FROM ad_placements WHERE id = ?", (placement_id,)).fetchone()[0]
        conn.close()
        self.assertEqual(status, "paused")

    def test_site_banner_is_injected_into_public_pages(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        self._post(
            client,
            "/admin/system/site/banners",
            {
                "kind": "general",
                "title": "Public notice",
                "body": "Visible banner body",
                "start_at": "",
                "end_at": "",
                "is_active": "1",
            },
        )
        public = client.get("/")
        self.assertEqual(public.status_code, 200)
        html = public.get_data(as_text=True)
        self.assertIn("Public notice", html)
        self.assertIn("Visible banner body", html)

    # -- social / Meta -----------------------------------------------------

    def test_social_poster_renders_preview_and_masks_tokens(self) -> None:
        sentinel = "SENTINEL_CAPI_TOKEN_DO_NOT_RENDER"
        os.environ["META_CAPI_ACCESS_TOKEN"] = sentinel
        try:
            client = app_module.app.test_client()
            self._login(client)
            response = client.get("/admin/content/social/poster")
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn("Today's generated post", html)
            self.assertIn("Dry-run preview", html)
            self.assertIn("Publish now", html)
            self.assertNotIn(sentinel, html)
            self.assertNotIn("EAANSGvqCD1k", html)  # no raw app token from settings either
        finally:
            os.environ.pop("META_CAPI_ACCESS_TOKEN", None)

    def test_social_dry_run_does_not_queue(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        before = self._queue_count()

        response = self._post(
            client,
            "/admin/content/social/poster",
            {"action": "preview"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Dry run: no post was published.", response.get_data(as_text=True))
        self.assertEqual(self._queue_count(), before)

    def test_social_publish_requires_confirmation(self) -> None:
        client = app_module.app.test_client()
        self._login(client)
        before = self._queue_count()

        response = self._post(
            client,
            "/admin/content/social/poster",
            {"action": "publish", "confirm": ""},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Publish confirmation required.", response.get_data(as_text=True))
        self.assertEqual(self._queue_count(), before)

    def test_social_api_preview_requires_auth(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/admin/api/social/preview")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json().get("error"), "authentication_required")

        self._login(client)
        response = client.get("/admin/api/social/preview")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertIn("text", payload)
        self.assertIn("total", payload)

    # -- health / backups --------------------------------------------------

    def test_health_page_and_backup(self) -> None:
        import blueprints.admin.ops_health as ops_health

        tmp_backups = Path(self.db_path).parent / "backups"
        tmp_backups.mkdir(exist_ok=True)
        original_backup_dir = ops_health.BACKUP_DIR
        ops_health.BACKUP_DIR = tmp_backups
        try:
            client = app_module.app.test_client()
            self._login(client)
            response = client.get("/admin/system/health")
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn("Database integrity", html)
            self.assertIn("Crontab", html)
            self.assertIn("Backups", html)

            backed = self._post(client, "/admin/system/health/backup", {"confirm": "yes"})
            self.assertEqual(backed.status_code, 200)
            self.assertIn("Backup created:", backed.get_data(as_text=True))
            backups = list(tmp_backups.glob("blotter-*.db"))
            self.assertGreaterEqual(len(backups), 1, "expected at least one new backup")
            conn = sqlite3.connect(backups[-1])
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            finally:
                conn.close()
        finally:
            ops_health.BACKUP_DIR = original_backup_dir

    def test_health_api_requires_auth(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/admin/api/health/logs")
        self.assertEqual(response.status_code, 401)

        self._login(client)
        response = client.get("/admin/api/health/logs?level=ERROR&lines=50")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertIn("lines", payload)
        self.assertLessEqual(len(payload["lines"]), 50)

    def test_maintenance_mode_blocks_public_but_not_admin(self) -> None:
        self._set_setting("site_maintenance_mode", "1")
        self._set_setting("site_maintenance_until", "2099-01-01T00:00:00+00:00")

        public = app_module.app.test_client()
        response = public.get("/")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers.get("Retry-After"), "300")

        admin_client = app_module.app.test_client()
        self._login(admin_client)
        admin_response = admin_client.get("/admin/system/site")
        self.assertEqual(admin_response.status_code, 200)

        # Auto-expiry: a past window must not block public traffic.
        self._set_setting("site_maintenance_until", "2000-01-01T00:00:00+00:00")
        after = app_module.app.test_client().get("/")
        self.assertEqual(after.status_code, 200)

    # -- static guards -----------------------------------------------------

    def test_new_modules_use_parameterized_sql_only(self) -> None:
        root = Path("/opt/montanablotter")
        modules = [
            root / "blueprints/admin/site_controls.py",
            root / "blueprints/admin/social.py",
            root / "blueprints/admin/support.py",
            root / "blueprints/admin/ops_health.py",
        ]
        forbidden = re.compile(r"execute\s*\(\s*f[\"']")
        for module in modules:
            source = module.read_text()
            self.assertIsNone(
                forbidden.search(source),
                f"{module.name} contains an f-string SQL statement",
            )
            self.assertNotIn(
                "execute(f\"",
                source,
                f"{module.name} concatenates SQL with an f-string",
            )

    # -- helper ------------------------------------------------------------

    def _queue_count(self) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM facebook_post_queue").fetchone()[0]
        except sqlite3.OperationalError:
            return 0
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
