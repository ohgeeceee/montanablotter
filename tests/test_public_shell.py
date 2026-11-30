import json
import os
import re
import tempfile
import unittest

import app as app_module
import config
import init_db


class PublicShellTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix='mb-public-shell-', suffix='.db')
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = getattr(app_module.config, 'DB_PATH', None)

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
        if self.previous_app_db_path is not None:
            app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_homepage_has_new_header(self):
        # The site-wide redesign renders pages inside the newspaper broadsheet,
        # whose masthead is the page header.
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        self.assertIn('mb-np-masthead', html)
        self.assertIn('mb-np-masthead__title', html)
        self.assertIn('Montana Blotter', html)

    def test_homepage_has_front_page_statistics(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('mb-np-stat-panel', response.data.decode('utf-8'))

    def test_public_metadata_and_stylesheets_are_complete(self):
        response = self.client.get('/learn')
        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        head = html.split('</head>', 1)[0]
        self.assertIn('<meta name="twitter:title"', head)
        self.assertIn('<meta name="twitter:description"', head)
        self.assertIn('mb-page-flip.css', head)

    def test_homepage_does_not_duplicate_tracking_or_misspell_social_identity(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        self.assertEqual(html.count('https://www.tiktok.com/ads/pixel/events.js'), 1)
        self.assertEqual(html.count('https://www.tiktok.com/i18n/pixel.js'), 1)
        self.assertIn('https://www.facebook.com/montanablotter', html)
        self.assertNotIn('https://www.facebook.com/montananablotter', html)

    def test_learn_chapter_jsonld_handles_quoted_titles(self):
        original_title = app_module._LEARN_CHAPTER_META[0]['title']
        quoted_title = 'When a police officer says "stop"'
        app_module._LEARN_CHAPTER_META[0]['title'] = quoted_title
        try:
            response = self.client.get('/learn/01-encounters')
        finally:
            app_module._LEARN_CHAPTER_META[0]['title'] = original_title

        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        blocks = re.findall(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            html,
            flags=re.DOTALL,
        )
        payloads = [json.loads(block) for block in blocks]
        article = next(payload for payload in payloads if payload.get('@type') == 'Article')
        self.assertEqual(article['headline'], quoted_title)
        self.assertEqual(article['mainEntityOfPage'], 'https://mtblotter.com/learn/01-encounters')

    def test_public_meta_descriptions_stay_within_social_length(self):
        for path in ('/', '/learn'):
            with self.subTest(path=path):
                response = self.client.get(path)
                html = response.data.decode('utf-8')
                match = re.search(r'<meta name="description" content="([^"]*)">', html)
                self.assertIsNotNone(match)
                self.assertLessEqual(len(match.group(1)), 160)

    def test_interior_pages_do_not_repeat_homepage_statistics(self):
        response = self.client.get('/learn')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('mb-np-stat-panel', response.data.decode('utf-8'))

    def test_learn_chapter_navigation_stacks_on_mobile(self):
        response = self.client.get('/learn/01-encounters')
        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        self.assertIn('grid-cols-1 sm:grid-cols-2', html)
        self.assertIn('divide-y sm:divide-y-0 sm:divide-x', html)

    def test_homepage_has_desktop_nav_links(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        self.assertIn('mb-np-nav', html)
        self.assertIn('Front Page', html)
        self.assertIn('href="/counties"', html)
        self.assertIn('href="/jail-bookings"', html)
        self.assertIn('href="/missing-persons"', html)

    def test_homepage_has_mobile_sheet(self):
        # Mobile navigation lives in the bottom tab bar + "More" drawer.
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        self.assertIn('public-mobile-tabbar', html)
        self.assertIn('id="mb-tab-bar"', html)
        self.assertIn('mb-more-drawer', html)
        self.assertIn('public-mobile-drawer', html)

    def test_homepage_has_new_footer(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        self.assertIn('mb-newspaper-fineprint', html)
        self.assertIn('href="/about"', html)
        self.assertIn('href="/transparency"', html)
        self.assertIn('href="/support"', html)

    def test_public_page_uses_new_shell(self):
        # Use /counties rather than /county/missoula because the county hub
        # currently triggers a pre-existing schema mismatch on fresh test DBs.
        response = self.client.get('/counties')
        self.assertEqual(response.status_code, 200)
        html = response.data.decode('utf-8')
        self.assertIn('mb-np-masthead', html)
        self.assertIn('mb-np-nav', html)
        self.assertIn('mb-newspaper-fineprint', html)

    def test_static_shell_css_is_loadable(self):
        response = self.client.get('/static/styles/shell.css')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'mb-shell-header', response.data)
        self.assertIn(b'mb-shell-footer', response.data)