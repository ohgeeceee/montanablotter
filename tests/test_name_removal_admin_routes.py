"""Focused tests for the admin name-removal review routes and template.

Runs against a temp SQLite DB with a fake super-admin session. Never touches
production. Covers the payment gate, reject reason requirement, bulk atomicity,
and that the queue renders the new audit/SLA UI.
"""

import os
import sqlite3
import tempfile
import unittest

import app as app_module
import config

SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE,
    password TEXT,
    password_hash TEXT,
    email TEXT,
    role TEXT,
    is_active INTEGER DEFAULT 1,
    last_login_at TEXT
);
CREATE TABLE name_suppression_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_user_id INTEGER,
    email TEXT NOT NULL,
    person_name TEXT NOT NULL,
    dob TEXT,
    county TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    stripe_session_id TEXT,
    stripe_payment_id TEXT,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    applied_at TEXT,
    rejection_reason TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    ip_address TEXT,
    notes TEXT
);
CREATE TABLE suppressed_names (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_name_normalized TEXT NOT NULL,
    county TEXT,
    request_id INTEGER,
    applied_by INTEGER,
    applied_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    ip_address TEXT,
    metadata_json TEXT,
    timestamp TEXT DEFAULT (datetime('now'))
);
"""


class AdminRouteTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT INTO users (id, username, password, password_hash, email, role, is_active) "
            "VALUES (1, 'admin', 'x', 'x', 'admin@example.com', 'super_admin', 1)"
        )
        self.conn.execute(
            "INSERT INTO name_suppression_requests "
            "(public_user_id, email, person_name, county, status, stripe_session_id, stripe_payment_id, created_at, ip_address) "
            "VALUES (2, 'unconfirmed@example.com', 'Unconfirmed Person', 'Flathead', 'pending', 'cs_test_1', NULL, "
            "datetime('now','-2 hours'), '203.0.113.1')"
        )
        self.conn.execute(
            "INSERT INTO name_suppression_requests "
            "(public_user_id, email, person_name, county, status, stripe_session_id, stripe_payment_id, created_at, ip_address) "
            "VALUES (2, 'payer@example.com', 'Paid Person', 'Flathead', 'pending', 'cs_test_2', 'pi_test_2', "
            "datetime('now','-3 hours'), '203.0.113.1')"
        )
        self.conn.commit()
        self.conn.close()

        previous_db = config.DB_PATH
        previous_app_db = app_module.config.DB_PATH
        config.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config['TESTING'] = True
        self.addCleanup(setattr, config, 'DB_PATH', previous_db)
        self.addCleanup(setattr, app_module.config, 'DB_PATH', previous_app_db)

        self.client = app_module.app.test_client()
        with self.client.session_transaction() as sess:
            sess['_user_id'] = '1'
            sess['_fresh'] = True
            sess['_csrf_token'] = 'test-token'

    def tearDown(self):
        os.unlink(self.db_path)

    def _post(self, path, **data):
        payload = {'csrf_token': 'test-token'}
        payload.update(data)
        return self.client.post(path, data=payload, follow_redirects=False)

    def _status(self, request_id):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(
                'SELECT status FROM name_suppression_requests WHERE id = ?', (request_id,)
            ).fetchone()[0]
        finally:
            conn.close()

    def _audit_actions(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return [row[0] for row in conn.execute('SELECT action FROM audit_logs ORDER BY id')]
        finally:
            conn.close()

    def test_queue_renders(self):
        response = self.client.get('/admin/name-removals?status=unreviewed')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('Name Removal Requests', body)
        self.assertIn('#1', body)
        self.assertIn('#2', body)
        self.assertIn('Unconfirmed', body)
        self.assertIn('Approve &amp; apply suppression', body)
        self.assertIn('72-hour', body)

    def test_single_approve_requires_payment_attestation(self):
        response = self._post('/admin/name-removals/1/approve')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._status(1), 'pending')
        self.assertEqual(self._audit_actions(), [])

        response = self._post('/admin/name-removals/1/approve', payment_verified='1')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._status(1), 'applied')
        actions = self._audit_actions()
        self.assertIn('name_removal.approve', actions)
        self.assertIn('name_removal.bulk_approve', actions)

    def test_reject_requires_reason(self):
        response = self._post('/admin/name-removals/2/reject', reason='   ')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._status(2), 'pending')
        self.assertNotIn('name_removal.reject', self._audit_actions())

        response = self._post('/admin/name-removals/2/reject', reason='Duplicate spam submission')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._status(2), 'rejected')
        self.assertIn('name_removal.reject', self._audit_actions())

    def test_queue_filters(self):
        response = self.client.get('/admin/name-removals?status=all&q=unconfirmed')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('Unconfirmed Person', body)
        self.assertNotIn('Paid Person', body)

        response = self.client.get('/admin/name-removals?status=flagged')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Unconfirmed Person', response.get_data(as_text=True))

    def test_bulk_approve_requires_all_payments_or_attestation(self):
        response = self._post(
            '/admin/name-removals/bulk', decision='approve', ids=['1', '2']
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._status(1), 'pending')
        self.assertEqual(self._status(2), 'pending')
        self.assertEqual(self._audit_actions(), [])

        response = self._post(
            '/admin/name-removals/bulk',
            decision='approve',
            ids=['1', '2'],
            payment_verified='1',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._status(1), 'applied')
        self.assertEqual(self._status(2), 'applied')
        actions = self._audit_actions()
        self.assertEqual(actions.count('name_removal.approve'), 2)
        self.assertIn('name_removal.bulk_approve', actions)

    def test_bulk_reject_requires_reason_and_audits(self):
        response = self._post('/admin/name-removals/bulk', decision='reject', ids=['1', '2'])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._status(1), 'pending')
        self.assertEqual(self._status(2), 'pending')

        response = self._post(
            '/admin/name-removals/bulk',
            decision='reject',
            ids=['1', '2'],
            reason='Duplicate submissions from one account',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._status(1), 'rejected')
        self.assertEqual(self._status(2), 'rejected')
        actions = self._audit_actions()
        self.assertEqual(actions.count('name_removal.reject'), 2)
        self.assertIn('name_removal.bulk_reject', actions)


if __name__ == '__main__':
    unittest.main()