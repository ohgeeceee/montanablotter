"""Coverage for the post-registration account control panel.

Focuses on the new saved-items flow: a signed-in reader can save a daily
report from its detail page, see it on /account/saved, and remove it again.
"""
import importlib
import os
import re
import sqlite3
import sys
import tempfile
import unittest

import config
import init_db


class AccountControlPanelTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix='mb-account-', suffix='.db')
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        sys.modules.pop('app', None)
        self.app_module = importlib.import_module('app')
        self.app_module.app.config['TESTING'] = True
        self._app_config = self.app_module.config
        self._previous_app_config_db_path = self._app_config.DB_PATH
        self._app_config.DB_PATH = self.db_path
        self.client = self.app_module.app.test_client()
        with self.client.session_transaction() as s:
            s.clear()

        init_db.init_database()
        init_db.migrate()

    def tearDown(self):
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        self._app_config.DB_PATH = self._previous_app_config_db_path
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

    def _register(self, email='control-panel@example.com'):
        page = self.client.get('/register')
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
        response = self.client.post('/register', data={
            'csrf_token': token,
            'display_name': 'Control Panel User',
            'email': email,
            'password': 'SuperSecret1!',
            'confirm_password': 'SuperSecret1!',
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/welcome')

    def _add_clean_post(self, title='Saved Daily Report'):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO blotters (filename, county, upload_date, incident_count, status, file_path) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ('control-panel.pdf', 'Gallatin', '2026-12-01', 1, 'processed', '/tmp/control-panel.pdf'),
            )
            blotter_id = conn.execute('SELECT id FROM blotters ORDER BY id DESC LIMIT 1').fetchone()[0]
            conn.execute(
                "INSERT INTO posts (title, county, incident_date, incident_type, agency_name, blotter_id, audit_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'clean')",
                (title, 'Gallatin', '2026-12-01', 'Traffic', 'Gallatin County Sheriff', blotter_id),
            )
            conn.commit()
            return conn.execute('SELECT id FROM posts ORDER BY id DESC LIMIT 1').fetchone()[0]
        finally:
            conn.close()

    def _add_clean_record(self, blotter_id, post_id, incident='Test record'):
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute(
                "INSERT INTO records (blotter_id, date, incident, incident_type, county, details) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (blotter_id, '2026-12-01', incident, 'Traffic', 'Gallatin', 'Test narrative.'),
            )
            record_id = cur.lastrowid
            conn.commit()
            return record_id
        finally:
            conn.close()

    def _csrf_from(self, html):
        match = re.search(r'var csrfToken = "([^"]+)"', html)
        if match:
            return match.group(1)
        match = re.search(r'name="csrf_token" value="([^"]+)"', html)
        self.assertIsNotNone(match, 'CSRF token not found in page')
        return match.group(1)

    def test_saved_items_flow_from_report_page(self):
        self._register()
        post_id = self._add_clean_post()

        page = self.client.get(f'/post/{post_id}')
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertIn('Save this report', body)
        self.assertIn('/account/saved/add/', body)
        token = self._csrf_from(body)

        saved = self.client.post(
            f'/account/saved/add/{post_id}',
            data={'csrf_token': token},
            follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(saved.headers['Location'], f'/post/{post_id}')

        saved_page = self.client.get('/account/saved')
        self.assertEqual(saved_page.status_code, 200)
        saved_body = saved_page.get_data(as_text=True)
        self.assertIn('Saved Daily Report', saved_body)
        self.assertIn('Open record', saved_body)

        removed = self.client.post(
            f'/account/saved/{post_id}/remove',
            data={'csrf_token': self._csrf_from(saved_body)},
        )
        self.assertEqual(removed.status_code, 302)
        self.assertEqual(removed.headers['Location'], '/account/saved')

        empty = self.client.get('/account/saved')
        self.assertIn('No saved items yet', empty.get_data(as_text=True))

    def test_welcome_lists_saved_report(self):
        self._register()
        post_id = self._add_clean_post(title='Another Saved Report')
        page = self.client.get(f'/post/{post_id}')
        token = self._csrf_from(page.get_data(as_text=True))
        saved = self.client.post(
            f'/account/saved/add/{post_id}',
            data={'csrf_token': token},
            follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(saved.headers['Location'], f'/post/{post_id}')

        welcome = self.client.get('/welcome')
        self.assertEqual(welcome.status_code, 200)
        body = welcome.get_data(as_text=True)
        self.assertIn('Another Saved Report', body)
        self.assertIn('Latest on your list', body)

    def test_record_page_save_flow(self):
        self._register()
        post_id = self._add_clean_post()
        conn = sqlite3.connect(self.db_path)
        try:
            blotter_id = conn.execute('SELECT blotter_id FROM posts WHERE id = ?', (post_id,)).fetchone()[0]
        finally:
            conn.close()
        record_id = self._add_clean_record(blotter_id, post_id)

        page = self.client.get(f'/record/{record_id}')
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertIn('Save this record', body)
        token = self._csrf_from(body)

        saved = self.client.post(
            f'/account/saved/add/{post_id}',
            data={'csrf_token': token, 'next': f'/record/{record_id}'},
            follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(saved.headers['Location'], f'/record/{record_id}')

        saved_page = self.client.get('/account/saved')
        self.assertEqual(saved_page.status_code, 200)
        self.assertIn('Saved Daily Report', saved_page.get_data(as_text=True))

    def test_record_page_prompts_sign_in_when_anonymous(self):
        self._register()
        post_id = self._add_clean_post()
        conn = sqlite3.connect(self.db_path)
        try:
            blotter_id = conn.execute('SELECT blotter_id FROM posts WHERE id = ?', (post_id,)).fetchone()[0]
        finally:
            conn.close()
        record_id = self._add_clean_record(blotter_id, post_id)

        self.client.get('/logout')
        page = self.client.get(f'/record/{record_id}')
        self.assertEqual(page.status_code, 200)
        self.assertIn('Sign in to save this record', page.get_data(as_text=True))

    def test_comments_page_lists_submitted_comment(self):
        self._register()
        post_id = self._add_clean_post()
        page = self.client.get(f'/post/{post_id}')
        token = self._csrf_from(page.get_data(as_text=True))

        submitted = self.client.post('/comments', data={
            'csrf_token': token,
            'content_type': 'daily_post',
            'content_id': str(post_id),
            'next': f'/post/{post_id}',
            'body': 'This is a test comment from the control panel.',
        }, follow_redirects=False)
        self.assertEqual(submitted.status_code, 302)

        comments_page = self.client.get('/account/comments')
        self.assertEqual(comments_page.status_code, 200)
        body = comments_page.get_data(as_text=True)
        self.assertIn('This is a test comment from the control panel.', body)
        self.assertIn('pending', body.lower())


if __name__ == '__main__':
    unittest.main()