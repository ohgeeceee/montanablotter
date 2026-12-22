"""SEO foundation tests: sitemap index pruning and checkout/success noindex.

These run against a throwaway SQLite DB (never production) and assert the
sitemap index does not advertise empty urlsets, that populated sections are
advertised with valid child sitemaps, and that transactional success/cancel
pages carry a noindex directive while normal pages stay indexable.
"""
import os
import pathlib
import re
import sqlite3
import tempfile
import unittest

import app as app_module
import config
import init_db


class SeoFoundationTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix='mb-seo-', suffix='.db')
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH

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
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _index(self) -> str:
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_sitemap_index_omits_empty_sections(self) -> None:
        index = self._index()
        self.assertNotIn('/sitemap-case-journeys.xml', index)
        self.assertNotIn('/sitemap-charges.xml', index)

    def test_sitemap_index_includes_sections_once_published(self) -> None:
        conn = app_module.get_db()
        conn.execute(
            "INSERT INTO case_journeys (slug, title, is_published) VALUES ('test-journey', 'Test Journey', 1)"
        )
        conn.execute(
            """
            INSERT INTO charge_explainers
                (incident_type, slug, title, body, excerpt, published)
            VALUES ('Theft', 'test-charge', 'Test Charge', 'Reference body', 'Reference excerpt', 1)
            """
        )
        conn.commit()
        conn.close()

        index = self._index()
        self.assertIn('/sitemap-case-journeys.xml', index)
        self.assertIn('/sitemap-charges.xml', index)

        journeys = self.client.get('/sitemap-case-journeys.xml').get_data(as_text=True)
        self.assertIn('https://mtblotter.com/case-journeys/test-journey', journeys)
        charges = self.client.get('/sitemap-charges.xml').get_data(as_text=True)
        self.assertIn('https://mtblotter.com/laws/charge/test-charge', charges)

    def test_checkout_success_pages_are_noindex_and_titled(self) -> None:
        expected_titles = {
            '/supporter/success': 'Subscription Confirmed | Montana Blotter',
            '/donate/success': 'Donation Complete | Montana Blotter',
        }
        for path, title in expected_titles.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertIn('name="robots" content="noindex, nofollow, noarchive"', html)
                self.assertIn(f'<title>{title}</title>', html)

    def test_normal_page_stays_indexable(self) -> None:
        response = self.client.get('/')
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('name="robots" content="noindex', html)
        self.assertNotIn('<title>  | Montana Blotter</title>', html)
        self.assertIn('<title>', html)

    def test_blotter_and_arrests_do_not_skip_heading_levels(self) -> None:
        for path in ('/blotter', '/arrests'):
            with self.subTest(path=path):
                html = self.client.get(path).get_data(as_text=True)
                h1_end = html.find('</h1>')
                self.assertGreater(h1_end, 0)
                after_h1 = html[h1_end + len('</h1>'):]
                next_level = re.search(r'<h([1-6])', after_h1)
                self.assertIsNotNone(next_level)
                self.assertEqual(next_level.group(1), '2')

    def test_filter_controls_are_explicitly_labeled(self) -> None:
        checks = {
            '/people': ['for="people-q"', 'id="people-q"', 'for="people-county"', 'id="people-county"'],
            '/courts': [
                'for="courts-search"', 'id="courts-search"',
                'for="courts-county"', 'id="courts-county"',
                'for="courts-court-type"', 'id="courts-court-type"',
            ],
            '/arrests': [
                'for="arrest-search-input"', 'id="arrest-search-input"',
                'for="arrest-county-select"', 'id="arrest-county-select"',
                'for="arrest-search-input-mobile"', 'for="arrest-county-select-mobile"',
            ],
        }
        for path, needles in checks.items():
            with self.subTest(path=path):
                html = self.client.get(path).get_data(as_text=True)
                for needle in needles:
                    self.assertIn(needle, html)

    def test_transactional_templates_carry_noindex(self) -> None:
        templates_dir = pathlib.Path(__file__).resolve().parents[1] / 'templates'
        names = [
            'advertise_attorney_checkout_cancel.html',
            'advertise_attorney_checkout_success.html',
            'advertise_attorney_sponsorship_thanks.html',
            'advertise_bail_checkout_cancel.html',
            'advertise_bail_checkout_success.html',
            'advertise_lawyers_checkout_cancel.html',
            'advertise_lawyers_checkout_success.html',
            'advertise_recovery_checkout_cancel.html',
            'advertise_recovery_checkout_success.html',
            'checkout_disposition_success.html',
            'checkout_name_removal_success.html',
            'checkout_subscription_cancel.html',
            'checkout_subscription_success.html',
            'checkout_warrant_success.html',
            'donate_cancel.html',
            'donate_success.html',
            'sponsored_success.html',
            'watchdog_success.html',
        ]
        for name in names:
            with self.subTest(template=name):
                self.assertIn('{% set noindex = true %}', (templates_dir / name).read_text())