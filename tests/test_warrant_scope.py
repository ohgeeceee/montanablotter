# Warrant-access scope tests (owner decision 2026-11-19).
#
# Model: /wanted pages are included with Pro and with the standalone
# warrant_access add-on. Plus does NOT include warrant access. The standalone
# plan is level 0: it grants no Plus-tier features.
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask, session as flask_session

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestWarrantScope(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = 'test-secret'

        self.pv_fd, self.pv_path = tempfile.mkstemp(suffix='.db')
        self.db_fd, self.db_path = tempfile.mkstemp(suffix='.db')
        self._init_dbs()

        def _tmp_pv():
            conn = sqlite3.connect(self.pv_path)
            conn.row_factory = sqlite3.Row
            return conn

        def _tmp_db():
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            return conn

        import services.monetization.paywall as paywall_module
        self._orig_connect_page_views = paywall_module.connect_page_views
        self._orig_get_db = paywall_module.get_db
        paywall_module.connect_page_views = _tmp_pv
        paywall_module.get_db = _tmp_db

        from services.monetization.paywall import (
            get_user_plan,
            user_has_access,
            user_has_warrant_access,
        )
        self.get_user_plan = get_user_plan
        self.user_has_access = user_has_access
        self.user_has_warrant_access = user_has_warrant_access

    def tearDown(self):
        import services.monetization.paywall as paywall_module
        paywall_module.connect_page_views = self._orig_connect_page_views
        paywall_module.get_db = self._orig_get_db
        os.close(self.pv_fd)
        os.unlink(self.pv_path)
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def _init_dbs(self):
        conn = sqlite3.connect(self.pv_path)
        conn.execute('''
            CREATE TABLE IF NOT EXISTS preview_views (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                viewer_type TEXT NOT NULL DEFAULT 'anonymous',
                viewer_id TEXT NOT NULL,
                resource_type TEXT NOT NULL DEFAULT 'incident',
                resource_id INTEGER,
                viewed_at TEXT DEFAULT (datetime('now'))
            )
        ''')
        conn.commit()
        conn.close()

        conn = sqlite3.connect(self.db_path)
        conn.execute('''
            CREATE TABLE IF NOT EXISTS public_users (
                id INTEGER PRIMARY KEY,
                email TEXT,
                is_active INTEGER DEFAULT 1,
                is_subscribed INTEGER DEFAULT 0,
                subscriber_plan TEXT DEFAULT 'scout',
                subscription_status TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.commit()
        conn.close()

    def _add_user(self, plan, status='active'):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                'INSERT INTO public_users (subscriber_plan, subscription_status) VALUES (?, ?)',
                (plan, status),
            ).lastrowid

    def _mock_anon(self):
        user = MagicMock()
        user.is_authenticated = False
        return patch('services.monetization.paywall.current_user', user)

    def _check(self, uid):
        with self.app.test_request_context(), self._mock_anon():
            flask_session['public_user_id'] = uid
            return (
                self.get_user_plan(),
                self.user_has_warrant_access(),
                self.user_has_access('plus'),
            )

    def test_plus_has_no_warrant_access(self):
        plan, warrant, plus = self._check(self._add_user('plus'))
        self.assertEqual(plan, 'plus')
        self.assertTrue(plus)
        self.assertFalse(warrant)

    def test_pro_includes_warrant_access(self):
        plan, warrant, plus = self._check(self._add_user('pro'))
        self.assertEqual(plan, 'pro')
        self.assertTrue(warrant)
        self.assertTrue(plus)

    def test_standalone_warrant_access_plan(self):
        plan, warrant, plus = self._check(self._add_user('warrant_access'))
        self.assertEqual(plan, 'warrant_access')
        self.assertTrue(warrant)
        self.assertFalse(plus)  # warrants only — no Plus-tier features

    def test_canceled_warrant_access_loses_access(self):
        plan, warrant, _plus = self._check(self._add_user('warrant_access', status='canceled'))
        self.assertEqual(plan, 'free')
        self.assertFalse(warrant)

    def test_legacy_plans_still_remap(self):
        plan, warrant, _plus = self._check(self._add_user('insider'))
        self.assertEqual(plan, 'plus')
        self.assertFalse(warrant)
        plan, warrant, _plus = self._check(self._add_user('professional'))
        self.assertEqual(plan, 'pro')
        self.assertTrue(warrant)


if __name__ == '__main__':
    unittest.main()
