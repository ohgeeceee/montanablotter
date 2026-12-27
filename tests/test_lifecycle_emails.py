"""Tests for the automated lifecycle email selection and dedupe ledger."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import app as app_module
import config
import init_db
from services.monetization.lifecycle import run_lifecycle


class LifecycleEmailTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-lifecycle-", suffix=".db")
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH
        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        init_db.init_database()
        init_db.migrate()
        init_db.ensure_lifecycle_email_schema(sqlite3.connect(self.db_path))
        self.now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _add_user(self, user_id: int, email: str, plan: str, activated: str, status: str = 'active', *, subscribed: int = 1, canceled_at: str = '') -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                '''
                INSERT INTO public_users
                    (id, email, password_hash, display_name, subscriber_plan, is_subscribed,
                     subscription_status, subscription_activated_at, subscription_canceled_at,
                     is_active, subscription_counties)
                VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, 1, 'Missoula')
                ''',
                (user_id, email, 'Test User', plan, subscribed, status, activated, canceled_at),
            )
            conn.commit()
        finally:
            conn.close()

    def _run(self, sender=None, **kwargs):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return run_lifecycle(conn, sender=sender, now=self.now, **kwargs)
        finally:
            conn.close()

    def test_welcome_day2_day7_monthly_and_winback_selection(self) -> None:
        self._add_user(1, 'welcome@example.com', 'plus', '2026-12-26 12:00:00')
        self._add_user(2, 'day2@example.com', 'pro', '2026-12-25 12:00:00')
        self._add_user(3, 'day7@example.com', 'plus', '2026-12-19 12:00:00')
        self._add_user(4, 'monthly@example.com', 'pro', '2026-11-27 12:00:00')
        self._add_user(5, 'winback@example.com', 'plus', '2026-10-01 12:00:00', 'canceled', subscribed=0, canceled_at='2026-11-12 12:00:00')
        sent = []

        def sender(email, subject, html, text):
            sent.append((email, subject))
            return True

        result = self._run(sender=sender, limit=100)
        self.assertEqual(result['sent'], 5)
        self.assertEqual(result['failed'], 0)
        subjects = {email: subject for email, subject in sent}
        self.assertIn('Welcome to Blotter Plus', subjects['welcome@example.com'])
        self.assertIn('Get more out of Blotter Pro', subjects['day2@example.com'])
        self.assertIn("What you're missing from Blotter Plus", subjects['day7@example.com'])
        self.assertIn('This month on Montana Blotter', subjects['monthly@example.com'])
        self.assertIn('We\'d like to keep your Montana records access', subjects['winback@example.com'])

        # A second run must not resend anything.
        second = self._run(sender=sender, limit=100)
        self.assertEqual(second['sent'], 0)
        self.assertEqual(second['skipped'], 5)

    def test_dry_run_does_not_send_or_record(self) -> None:
        self._add_user(1, 'welcome@example.com', 'plus', '2026-12-26 12:00:00')
        sender_calls = []
        result = self._run(sender=lambda *args: sender_calls.append(args) or True, dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertEqual(len(result['due']), 1)
        self.assertEqual(sender_calls, [])
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM lifecycle_emails').fetchone()[0], 0)
        finally:
            conn.close()

    def test_failed_send_is_not_recorded(self) -> None:
        self._add_user(1, 'welcome@example.com', 'plus', '2026-12-26 12:00:00')
        result = self._run(sender=lambda *args: False)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['sent'], 0)
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM lifecycle_emails').fetchone()[0], 0)
        finally:
            conn.close()

    def test_cli_dry_run(self) -> None:
        self._add_user(1, 'welcome@example.com', 'plus', '2026-12-26 12:00:00')
        import subprocess
        env = os.environ.copy()
        env['MB_DB_PATH'] = self.db_path
        proc = subprocess.run(
            [sys.executable, 'scripts/ops/lifecycle_emails.py', '--dry-run', '--db', self.db_path],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(payload['dry_run'])
        self.assertEqual(len(payload['due']), 1)
        self.assertEqual(payload['due'][0]['stage'], 'welcome')
