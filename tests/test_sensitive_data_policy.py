import os
import tempfile
import unittest

import app as app_module
import config
import init_db


class SensitiveDataPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-sensitive-", suffix=".db")
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH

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

    def test_sensitive_data_policy_page_and_cross_links(self) -> None:
        client = app_module.app.test_client()
        response = client.get("/sensitive-data")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        for fragment in (
            "Sensitive Data Policy",
            "Victims, survivors, and witnesses",
            "offender",
            "Suppression and name removal",
            "December 25, 2026",
            "/remove-my-name",
            "records@mtblotter.com",
        ):
            self.assertIn(fragment, body)

        privacy = client.get("/privacy").get_data(as_text=True)
        self.assertIn("/sensitive-data", privacy)
        self.assertIn("Sensitive Data Policy", privacy)

        footer = client.get("/").get_data(as_text=True)
        self.assertIn("/sensitive-data", footer)