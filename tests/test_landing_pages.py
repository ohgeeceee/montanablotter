"""Landing-page and UTM-attribution coverage for priority Montana counties."""
import os
import sqlite3
import tempfile
import unittest

import bcrypt

import app as app_module
import config
import init_db


class LandingPageTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix='mb-landing-', suffix='.db')
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config['TESTING'] = True

        init_db.init_database()
        init_db.migrate()
        self.client = app_module.app.test_client()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = config.DB_PATH
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def test_configured_landing_pages_render(self) -> None:
        self.assertEqual(len(app_module.LANDING_COUNTIES), 10)
        for slug in sorted(app_module.LANDING_COUNTIES):
            with self.subTest(county=slug):
                response = self.client.get(f'/landing/{slug}')
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                self.assertIn('Create a free account', body)
                self.assertIn('County snapshot', body)
                self.assertIn('/county/', body)

    def test_landing_page_records_view(self) -> None:
        response = self.client.get(
            '/landing/yellowstone'
            '?utm_source=google&utm_medium=cpc&utm_campaign=test_campaign'
            '&utm_content=yellowstone_billings&utm_term=jail+roster'
        )
        self.assertEqual(response.status_code, 200)
        row = self._query(
            'SELECT landing_slug, utm_source, utm_medium, utm_campaign, utm_content, utm_term '
            'FROM landing_page_views ORDER BY id DESC LIMIT 1'
        )
        self.assertIsNotNone(row)
        self.assertEqual(row['landing_slug'], 'yellowstone')
        self.assertEqual(row['utm_source'], 'google')
        self.assertEqual(row['utm_medium'], 'cpc')
        self.assertEqual(row['utm_campaign'], 'test_campaign')
        self.assertEqual(row['utm_content'], 'yellowstone_billings')
        self.assertEqual(row['utm_term'], 'jail roster')

    def test_logged_in_user_captures_landing_utms(self) -> None:
        response = self.client.post(
            '/register',
            data={
                'display_name': 'Returning User',
                'email': 'returning-user@example.com',
                'password': 'SuperSecret1!',
                'confirm_password': 'SuperSecret1!',
                'next': '/welcome',
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)

        landing = self.client.get(
            '/landing/missoula'
            '?utm_source=meta&utm_medium=paidsocial&utm_campaign=test_campaign'
            '&utm_content=missoula&utm_term=roster'
        )
        self.assertEqual(landing.status_code, 200)
        row = self._query(
            'SELECT utm_source, utm_medium, utm_campaign, utm_content, utm_term, landing_slug '
            'FROM public_users WHERE email = ?',
            ('returning-user@example.com',),
        )
        self.assertIsNotNone(row)
        self.assertEqual(row['utm_source'], 'meta')
        self.assertEqual(row['utm_medium'], 'paidsocial')
        self.assertEqual(row['utm_campaign'], 'test_campaign')
        self.assertEqual(row['utm_content'], 'missoula')
        self.assertEqual(row['utm_term'], 'roster')
        self.assertEqual(row['landing_slug'], 'missoula')

    def _login_super_admin(self):
        password_hash = bcrypt.hashpw(b'AdminPass1!', bcrypt.gensalt()).decode('utf-8')
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.execute(
                'INSERT INTO users (username, password, email, role, is_active) '
                "VALUES (?, ?, ?, 'super_admin', 1)",
                ('landing-admin', password_hash, 'landing-admin@example.com'),
            )
            user_id = cursor.lastrowid
            conn.commit()
        finally:
            conn.close()

        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(user_id)
            sess['_fresh'] = True

    def test_admin_landing_conversions_renders_for_super_admin(self) -> None:
        response = self.client.get('/admin/operations/landing-conversions')
        self.assertEqual(response.status_code, 302)

        self._login_super_admin()
        response = self.client.get('/admin/operations/landing-conversions')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Landing Conversions', response.get_data(as_text=True))

    def test_admin_landing_link_builder_renders_for_super_admin(self) -> None:
        response = self.client.get('/admin/operations/landing-links')
        self.assertEqual(response.status_code, 302)

        self._login_super_admin()
        response = self.client.get('/admin/operations/landing-links')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('Campaign Link Builder', body)
        self.assertIn('utm_source', body)
        self.assertIn('yellowstone_billings', body)
        self.assertIn('lewis_clark_helena', body)

    def test_unknown_landing_page_returns_404(self) -> None:
        response = self.client.get('/landing/not-a-county')
        self.assertEqual(response.status_code, 404)

    def test_landing_pages_are_signin_exempt(self) -> None:
        previous = os.environ.get('MB_REQUIRE_SIGNIN')
        os.environ['MB_REQUIRE_SIGNIN'] = 'true'
        try:
            response = self.client.get(
                '/landing/yellowstone'
                '?utm_source=google&utm_medium=cpc&utm_campaign=test_campaign'
                '&utm_content=yellowstone_billings'
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn('Create a free account', response.get_data(as_text=True))
        finally:
            if previous is None:
                os.environ.pop('MB_REQUIRE_SIGNIN', None)
            else:
                os.environ['MB_REQUIRE_SIGNIN'] = previous

    def test_landing_cta_preserves_utm_values(self) -> None:
        response = self.client.get(
            '/landing/yellowstone'
            '?utm_source=google&utm_medium=cpc&utm_campaign=test_campaign'
            '&utm_content=yellowstone_billings&utm_term=jail+roster'
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('utm_source=google', body)
        self.assertIn('utm_content=yellowstone_billings', body)
        self.assertIn('landing_slug=yellowstone', body)

    def test_registration_captures_session_utms(self) -> None:
        landing = self.client.get(
            '/landing/missoula'
            '?utm_source=meta&utm_medium=paidsocial&utm_campaign=test_campaign'
            '&utm_content=missoula&utm_term=roster'
        )
        self.assertEqual(landing.status_code, 200)

        response = self.client.post(
            '/register',
            data={
                'display_name': 'Landing User',
                'email': 'landing-user@example.com',
                'password': 'SuperSecret1!',
                'confirm_password': 'SuperSecret1!',
                'next': '/welcome',
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        row = self._query(
            'SELECT utm_source, utm_medium, utm_campaign, utm_content, utm_term, landing_slug '
            'FROM public_users WHERE email = ?',
            ('landing-user@example.com',),
        )
        self.assertIsNotNone(row)
        self.assertEqual(row['utm_source'], 'meta')
        self.assertEqual(row['utm_medium'], 'paidsocial')
        self.assertEqual(row['utm_campaign'], 'test_campaign')
        self.assertEqual(row['utm_content'], 'missoula')
        self.assertEqual(row['utm_term'], 'roster')
        self.assertEqual(row['landing_slug'], 'missoula')


if __name__ == '__main__':
    unittest.main()