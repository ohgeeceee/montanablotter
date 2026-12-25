import os
import tempfile
import unittest
from unittest.mock import patch

import app as app_module
import config
import init_db


class WireProductTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-wire-", suffix=".db")
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH
        self._signin_patcher = patch.dict(os.environ, {"MB_REQUIRE_SIGNIN": "false"})
        self._signin_patcher.start()

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config["TESTING"] = True
        init_db.migrate()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)
        self._signin_patcher.stop()

    def test_wire_pages_and_daily_brief_are_public(self) -> None:
        client = app_module.app.test_client()
        for path in (
            "/jail-wire",
            "/court-wire",
            "/data-sources",
            "/consumer-protection",
            "/daily-brief",
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, 200, path)

        jail = client.get("/jail-wire").get_data(as_text=True)
        self.assertIn("Montana Jail Wire", jail)
        self.assertIn("New jail bookings", jail)

        court = client.get("/court-wire").get_data(as_text=True)
        self.assertIn("Montana Court Wire", court)
        self.assertIn("Next hearings", court)

        sources = client.get("/data-sources").get_data(as_text=True)
        self.assertIn("Every source, every gap", sources)
        self.assertIn("Jail booking feeds", sources)

        consumer = client.get("/consumer-protection").get_data(as_text=True)
        self.assertIn("Verified actions", consumer)
        self.assertIn("No verified consumer-protection actions", consumer)

        brief = client.get("/daily-brief").get_data(as_text=True)
        self.assertIn("Daily brief", brief)
        self.assertIn("Jail wire", brief)
        self.assertIn("Court wire", brief)
        self.assertIn("Consumer protection", brief)

    def test_new_pages_are_exempt_when_signin_wall_is_enabled(self) -> None:
        with patch.dict(os.environ, {"MB_REQUIRE_SIGNIN": "true"}):
            client = app_module.app.test_client()
            for path in (
                "/jail-wire",
                "/court-wire",
                "/data-sources",
                "/consumer-protection",
                "/daily-brief",
                "/daily-brief.rss",
            ):
                response = client.get(path)
                self.assertEqual(response.status_code, 200, path)
                self.assertNotIn("/login?next=", response.headers.get("Location", ""))

    def test_license_listing_applies_publication_gate(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/license-sanctions")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("No verified sanctions", body)
        self.assertNotIn("Montana Department</td>", body)
        self.assertNotIn("Montana Board</td>", body)

    def test_daily_brief_rss_is_well_formed(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/daily-brief.rss")
        self.assertEqual(response.status_code, 200)
        self.assertIn("rss+xml", response.content_type)
        body = response.get_data(as_text=True)
        self.assertIn("<rss version=\"2.0\">", body)
        self.assertIn("<item>", body)
        self.assertIn("/daily-brief", body)

    def test_wire_apis_require_bearer_tokens(self) -> None:
        client = app_module.app.test_client()
        for path in (
            "/api/v1/data/jail-wire",
            "/api/v1/data/court-wire",
            "/api/v1/data/consumer-protection",
            "/api/v1/data/daily-brief",
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, 401, path)
            self.assertEqual(response.get_json()["error"], "missing_bearer_token")

    def test_static_sitemap_includes_wire_pages(self) -> None:
        client = app_module.app.test_client()
        body = client.get("/sitemap-static.xml").get_data(as_text=True)
        for path in ("/jail-wire", "/court-wire", "/consumer-protection", "/data-sources", "/daily-brief"):
            self.assertIn(path, body)