"""Regression coverage for double opt-in email digests and self-serve subscriptions.

Covers the public /subscribe flow, the /account digest toggle/county sync,
the /account/subscription page (free state plus cancel/resume), the /pricing
logged-in digest CTA, and the admin subscriber list/resend/export paths.
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

import config
import init_db
import app as app_module


class EmailListSubscriptionTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix='mb-email-subs-', suffix='.db')
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH
        self.previous_testing = app_module.app.config.get('TESTING')

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        sys.modules.pop('app', None)
        self.app_module = importlib.import_module('app')
        self.app_module.app.config['TESTING'] = True
        self._app_config = self.app_module.config
        self._app_config.DB_PATH = self.db_path
        self.client = self.app_module.app.test_client()
        with self.client.session_transaction() as session:
            session.clear()

        init_db.init_database()
        init_db.migrate()

        schema_conn = self.app_module.get_db()
        self.app_module._ensure_subscriber_schema(schema_conn)
        schema_conn.close()

        self._mail_patcher = mock.patch.object(
            self.app_module, 'send_morning_briefing_email', return_value=True)
        self._mail_patcher.start()

    def tearDown(self) -> None:
        self._mail_patcher.stop()
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        self._app_config.DB_PATH = self.previous_app_db_path
        self.app_module.app.config['TESTING'] = self.previous_testing
        sys.modules.pop('app', None)
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _row(self, sql, params=()):
        rows = self._query(sql, params)
        return rows[0] if rows else None

    def _create_public_user(self, email: str, *, subscribe_digest=0,
                            subscription_counties='') -> int:
        conn = self.app_module.get_db()
        try:
            cursor = conn.execute(
                '''INSERT INTO public_users
                   (email, password_hash, display_name, is_active,
                    subscribe_digest, subscription_counties)
                   VALUES (?, ?, 'Digest Tester', 1, ?, ?)''',
                (email, 'not-used-in-tests', subscribe_digest, subscription_counties),
            )
            conn.commit()
            return int(cursor.lastrowid)
        finally:
            conn.close()

    def _login_public(self, user_id: int) -> None:
        with self.client.session_transaction() as session:
            session['public_user_id'] = int(user_id)

    def _create_admin(self, email: str = 'admin-test@example.com') -> int:
        conn = self.app_module.get_db()
        try:
            cursor = conn.execute(
                '''INSERT INTO users (username, password, email, role, is_active)
                   VALUES (?, ?, ?, 'super_admin', 1)''',
                ('email-subs-admin', 'not-used-in-tests', email),
            )
            conn.commit()
            return int(cursor.lastrowid)
        finally:
            conn.close()

    def _login_admin(self, user_id: int) -> None:
        with self.client.session_transaction() as session:
            session['_user_id'] = str(user_id)
            session['_fresh'] = True
            session['_csrf_token'] = 'test-csrf-token'

    def _subscribe(self, email, counties=('Gallatin',), resend='0'):
        return self.client.post(
            '/subscribe',
            data={
                'email': email,
                'counties': list(counties),
                'source': 'subscribe_page',
                'resend': resend,
            },
        )

    def _pending_row(self, email: str):
        return self._row(
            '''SELECT id, active, confirm_token, counties, source, consent_source, user_id
               FROM subscribers WHERE email = ?''',
            (email,),
        )

    # ------------------------------------------------------------------
    # Public /subscribe double opt-in
    # ------------------------------------------------------------------
    def test_subscribe_creates_pending_then_confirm_activates(self):
        response = self._subscribe('double-optin@example.com', ('Gallatin', 'Flathead'))
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('Check your email to confirm', body)

        row = self._pending_row('double-optin@example.com')
        self.assertIsNotNone(row)
        self.assertEqual(int(row['active']), 0)
        self.assertTrue(row['confirm_token'])
        self.assertEqual(row['counties'], 'Gallatin,Flathead')
        self.assertEqual(row['source'], 'subscribe_page')
        self.assertEqual(row['consent_source'], 'subscribe_page')
        self.assertEqual(self._query(
            "SELECT COUNT(*) AS c FROM subscribers WHERE email='double-optin@example.com' AND active=1"
        )[0]['c'], 0)

        confirm = self.client.get(f"/subscribe/confirm/{row['confirm_token']}")
        self.assertEqual(confirm.status_code, 302)
        self.assertEqual(confirm.headers['Location'], '/subscribe?confirmed=1')

        active = self._row(
            'SELECT active, confirm_token, confirmed_at FROM subscribers WHERE email=?',
            ('double-optin@example.com',),
        )
        self.assertEqual(int(active['active']), 1)
        self.assertIsNone(active['confirm_token'])
        self.assertTrue(active['confirmed_at'])

        events = self._query(
            "SELECT event_type FROM subscribe_events "
            "WHERE email_hash = ? AND event_type = 'subscribe_confirmed'",
            (self.app_module._subscriber_email_hash('double-optin@example.com'),),
        )
        self.assertEqual(len(events), 1)

    def test_subscribe_pending_resend_rotates_token_and_confirm(self):
        self._subscribe('resend@example.com', ('Gallatin',))
        original = self._pending_row('resend@example.com')
        self.assertTrue(original['confirm_token'])

        response = self._subscribe('resend@example.com', ('Gallatin',), resend='1')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Check your email to confirm', response.get_data(as_text=True))

        rotated = self._pending_row('resend@example.com')
        self.assertTrue(rotated['confirm_token'])
        self.assertNotEqual(rotated['confirm_token'], original['confirm_token'])
        self.assertEqual(int(rotated['active']), 0)

        self.assertEqual(
            self.client.get(f"/subscribe/confirm/{original['confirm_token']}").status_code,
            200,
        )
        old_row = self._row('SELECT active FROM subscribers WHERE email=?', ('resend@example.com',))
        self.assertEqual(int(old_row['active']), 0)

        confirmed = self.client.get(f"/subscribe/confirm/{rotated['confirm_token']}")
        self.assertEqual(confirmed.status_code, 302)
        active = self._row('SELECT active FROM subscribers WHERE email=?', ('resend@example.com',))
        self.assertEqual(int(active['active']), 1)

    def test_subscribe_invalid_token_does_not_activate(self):
        self._subscribe('invalid-token@example.com', ('Gallatin',))
        row = self._pending_row('invalid-token@example.com')
        response = self.client.get('/subscribe/confirm/not-a-real-token')
        self.assertEqual(response.status_code, 200)
        self.assertIn('invalid or has expired', response.get_data(as_text=True))
        current = self._row('SELECT active, confirm_token FROM subscribers WHERE email=?',
                           ('invalid-token@example.com',))
        self.assertEqual(int(current['active']), 0)
        self.assertEqual(current['confirm_token'], row['confirm_token'])

    def test_subscribe_active_updates_preferences_without_duplicate(self):
        self._subscribe('existing@example.com', ('Gallatin',))
        token = self._pending_row('existing@example.com')['confirm_token']
        self.client.get(f"/subscribe/confirm/{token}")

        response = self._subscribe('existing@example.com', ('Flathead', 'Gallatin'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Preferences Updated!', response.get_data(as_text=True))

        rows = self._query(
            "SELECT id, active, counties FROM subscribers WHERE email='existing@example.com'"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0]['active']), 1)
        self.assertEqual(rows[0]['counties'], 'Flathead,Gallatin')

    # ------------------------------------------------------------------
    # /account digest toggle and county sync
    # ------------------------------------------------------------------
    def test_account_update_digest_subscription_and_counties(self):
        user_id = self._create_public_user(
            'account-digest@example.com', subscribe_digest=0, subscription_counties='')
        self._login_public(user_id)

        response = self.client.post(
            '/account/update-digest-subscription',
            data={'enabled': '1', 'csrf_token': 'test-csrf-token'},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Check your email to confirm', response.get_data(as_text=True))
        pending = self._pending_row('account-digest@example.com')
        self.assertEqual(int(pending['active']), 0)
        self.assertTrue(pending['confirm_token'])
        user = self._row('SELECT subscribe_digest FROM public_users WHERE id=?', (user_id,))
        self.assertEqual(int(user['subscribe_digest']), 1)

        response = self.client.post(
            '/account/update-counties',
            data={'counties': ['Gallatin'], 'csrf_token': 'test-csrf-token'},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Check your email to confirm', response.get_data(as_text=True))
        conn = self.app_module.get_db()
        try:
            conn.execute(
                "INSERT INTO blotters (filename, county, upload_date) "
                "VALUES ('test.pdf', 'Gallatin', '2026-12-22')"
            )
            blotter_id = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            conn.execute(
                "INSERT INTO posts (title, county, blotter_id) "
                "VALUES ('Test Post', 'Gallatin', ?)",
                (blotter_id,),
            )
            conn.commit()
        finally:
            conn.close()
        response = self.client.post(
            '/account/update-counties',
            data={'counties': ['Gallatin'], 'csrf_token': 'test-csrf-token'},
            follow_redirects=True,
        )
        synced = self._pending_row('account-digest@example.com')
        self.assertEqual(synced['counties'], 'Gallatin')
        self.assertEqual(int(synced['active']), 0)
        self.assertTrue(synced['confirm_token'])

        response = self.client.post(
            '/account/update-digest-subscription',
            data={'enabled': '0', 'csrf_token': 'test-csrf-token'},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Not subscribed', response.get_data(as_text=True))
        unsubscribed = self._row(
            'SELECT active, confirm_token FROM subscribers WHERE email=?',
            ('account-digest@example.com',),
        )
        self.assertEqual(int(unsubscribed['active']), 0)
        self.assertIsNone(unsubscribed['confirm_token'])
        user = self._row('SELECT subscribe_digest FROM public_users WHERE id=?', (user_id,))
        self.assertEqual(int(user['subscribe_digest']), 0)

    def test_account_subscription_free_page_and_cancel_guard(self):
        user_id = self._create_public_user('account-sub@example.com')
        self._login_public(user_id)

        response = self.client.get('/account/subscription')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('Subscription &amp; Billing', body)
        self.assertIn('Free plan', body)

        cancel = self.client.post(
            '/account/subscription/cancel',
            follow_redirects=True,
        )
        self.assertEqual(cancel.status_code, 200)
        self.assertIn('No subscription found', cancel.get_data(as_text=True))

    def test_account_subscription_cancel_and_resume_with_stripe_mock(self):
        user_id = self._create_public_user('account-stripe@example.com')
        conn = self.app_module.get_db()
        try:
            conn.execute(
                '''UPDATE public_users
                   SET stripe_subscription_id='sub_test_123',
                       subscriber_plan='plus',
                       is_subscribed=1,
                       subscription_status='active'
                   WHERE id=?''',
                (user_id,),
            )
            conn.commit()
        finally:
            conn.close()
        self._login_public(user_id)

        fake_subscription = {
            'id': 'sub_test_123',
            'status': 'active',
            'current_period_end': 1767225600,
            'cancel_at_period_end': False,
            'canceled_at': None,
        }
        with mock.patch('stripe.Subscription.retrieve', return_value=fake_subscription), \
                mock.patch('stripe.Subscription.modify') as modify:
            page = self.client.get('/account/subscription')
            self.assertEqual(page.status_code, 200)
            body = page.get_data(as_text=True)
            self.assertIn('Blotter Plus', body)
            self.assertIn('Current period ends', body)

            cancel = self.client.post('/account/subscription/cancel')
            self.assertEqual(cancel.status_code, 302)
            modify.assert_called_with('sub_test_123', cancel_at_period_end=True)

            resume = self.client.post('/account/subscription/resume')
            self.assertEqual(resume.status_code, 302)
            modify.assert_called_with('sub_test_123', cancel_at_period_end=False)

    def test_pricing_logged_in_free_digest_shows_manage_cta(self):
        user_id = self._create_public_user('pricing-digest@example.com')
        conn = self.app_module.get_db()
        try:
            conn.execute(
                '''INSERT INTO subscribers
                   (email, counties, token, confirm_token, active, source, user_id,
                    consent_source, consent_at)
                   VALUES (?, 'Gallatin', '', 'token-abc', 1, 'subscribe_page', ?, 'subscribe_page', datetime('now'))''',
                ('pricing-digest@example.com', user_id),
            )
            conn.commit()
        finally:
            conn.close()
        self._login_public(user_id)

        response = self.client.get('/pricing')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('Manage digest', body)
        self.assertNotIn('Current Plan', body)

    # ------------------------------------------------------------------
    # Newsletter landing form
    # ------------------------------------------------------------------
    def test_newsletter_landing_posts_to_double_opt_in(self):
        response = self.client.get('/newsletter')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Subscribe', response.get_data(as_text=True))

        response = self.client.post(
            '/subscribe',
            data={
                'email': 'newsletter@example.com',
                'counties': ['Gallatin'],
                'source': 'newsletter_landing',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Check your email to confirm', response.get_data(as_text=True))
        row = self._pending_row('newsletter@example.com')
        self.assertEqual(row['source'], 'newsletter_landing')

    # ------------------------------------------------------------------
    # Admin subscriber list, resend, export
    # ------------------------------------------------------------------
    def test_admin_subscribers_pending_filter_resend_and_export(self):
        admin_id = self._create_admin()
        self._login_admin(admin_id)

        conn = self.app_module.get_db()
        try:
            cursor = conn.execute(
                '''INSERT INTO subscribers
                   (email, counties, token, confirm_token, active, source,
                    consent_source, consent_at)
                   VALUES ('admin-pending@example.com', 'Gallatin,Flathead', '', 'pending-token', 0,
                           'subscribe_page', 'subscribe_page', datetime('now'))''',
            )
            conn.commit()
            subscriber_id = int(cursor.lastrowid)
        finally:
            conn.close()

        response = self.client.get('/admin/audience/subscribers?status=pending')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('admin-pending@example.com', body)
        self.assertIn('Pending confirmation', body)

        export = self.client.get('/admin/audience/subscribers/export.csv?status=pending')
        self.assertEqual(export.status_code, 200)
        self.assertEqual(export.mimetype, 'text/csv')
        csv_text = export.get_data(as_text=True)
        self.assertIn('admin-pending@example.com', csv_text)
        self.assertIn('status,confirmed_at,consent_source,user_id', csv_text)
        self.assertIn('pending,', csv_text)

        resend = self.client.post(
            f'/admin/audience/subscribers/{subscriber_id}/resend',
            data={'csrf_token': 'test-csrf-token'},
            follow_redirects=True,
        )
        self.assertEqual(resend.status_code, 200)
        rotated = self._row(
            'SELECT confirm_token, active FROM subscribers WHERE id=?', (subscriber_id,)
        )
        self.assertNotEqual(rotated['confirm_token'], 'pending-token')
        self.assertEqual(int(rotated['active']), 0)
        self.assertIn('Confirmation email resent', resend.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()