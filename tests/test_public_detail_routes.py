import json
import os
import re
import sqlite3
import tempfile
import unittest
import uuid
from unittest import mock

import app as app_module
import config
import init_db


class PublicDetailRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix='mb-public-detail-', suffix='.db')
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config['TESTING'] = True

        bootstrap_conn = sqlite3.connect(self.db_path)
        bootstrap_conn.execute(
            """
            CREATE TABLE IF NOT EXISTS subscribers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                counties TEXT DEFAULT '',
                token TEXT NOT NULL,
                active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        bootstrap_conn.commit()
        bootstrap_conn.close()

        init_db.init_database()
        init_db.migrate()
        conn = sqlite3.connect(self.db_path)
        for statement in [
            "ALTER TABLE bail_ad_orders ADD COLUMN simulator_logo_path TEXT",
            "ALTER TABLE bail_ad_orders ADD COLUMN simulator_target_url TEXT",
        ]:
            try:
                conn.execute(statement)
            except sqlite3.OperationalError:
                pass
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _seed_public_report(self, audit_status: str = 'clean') -> tuple[int, int]:
        conn = app_module.get_db()
        blotter_id = conn.execute(
            """
            INSERT INTO blotters (
                filename, county, status, file_path, source_type
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                'yellowstone-daily-report.pdf',
                'Yellowstone',
                'processed',
                '/root/montanablotter/uploads/yellowstone-daily-report.pdf',
                'local_pdf',
            ),
        ).lastrowid
        post_id = conn.execute(
            """
            INSERT INTO posts (
                record_id, blotter_id, title, summary, city, county, agency_type,
                agency_name, incident_date, incident_type, created_at, audit_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                None,
                blotter_id,
                'Daily Activity Report - Yellowstone',
                'Lead summary line.\nSecond summary line.',
                'Billings',
                'Yellowstone',
                'police',
                'Billings Police Department',
                '2026-04-10',
                'Theft',
                '2026-04-10 08:00:00',
                audit_status,
            ),
        ).lastrowid
        record_id = conn.execute(
            """
            INSERT INTO records (
                blotter_id, cfs_number, date, time, incident, incident_type, location,
                details, county, officer, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                blotter_id,
                'CFS26-1001',
                '2026-04-10',
                '09:15',
                'Theft',
                'Theft',
                '123 Main St',
                'Caller reported a theft from a parked vehicle.',
                'Yellowstone',
                'D12',
                '2026-04-10 09:20:00',
            ),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO command_logs (record_id, timestamp, officer, entry)
            VALUES (?, ?, ?, ?)
            """,
            (
                record_id,
                '2026-04-10 09:30:00',
                'D12',
                'Officer documented the scene and collected witness information.',
            ),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO charge_explainers (
                incident_type, slug, title, body, excerpt, charge_category, published
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                'Theft',
                'theft',
                'Theft in Montana',
                'Reference body',
                'Reference excerpt',
                'Property',
                1,
            ),
        )
        conn.commit()
        conn.close()
        return int(post_id), int(record_id)

    def _seed_blog_post(
        self,
        *,
        slug: str | None = None,
        title: str = 'Montana Weekly County Digest',
        excerpt: str = 'Digest excerpt',
        published: int = 1,
    ) -> str:
        slug_value = slug or f'montana-weekly-county-digest-{uuid.uuid4().hex[:8]}'
        conn = app_module.get_db()
        conn.execute(
            """
            INSERT INTO blog_posts (title, slug, body, excerpt, author, published, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                title,
                slug_value,
                '# Weekly digest\n\nBody copy.',
                excerpt,
                'Montana Blotter',
                published,
                '2026-04-25 09:00:00',
            ),
        )
        conn.commit()
        conn.close()
        return slug_value

    def test_post_detail_route_renders_existing_post(self) -> None:
        post_id, _ = self._seed_public_report()

        client = app_module.app.test_client()
        response = client.get(f'/post/{post_id}')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Daily Activity Report - Yellowstone', html)
        self.assertIn('Incident Log Behind This Report', html)
        self.assertIn('/record/', html)
        self.assertIn('/laws/charge/theft', html)
        self.assertIn('Open Original PDF', html)
        self.assertIn('/uploads/yellowstone-daily-report.pdf', html)
        self.assertNotIn('123 Main St', html)
        self.assertIn('[redacted home address]', html)

    def test_record_detail_route_renders_existing_record(self) -> None:
        post_id, record_id = self._seed_public_report()

        client = app_module.app.test_client()
        response = client.get(f'/record/{record_id}')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Incident Record', html)
        self.assertIn('Command Log', html)
        self.assertIn('/post/' + str(post_id), html)
        self.assertIn('Officer documented the scene', html)
        self.assertIn('Open Source PDF', html)
        self.assertIn('/uploads/yellowstone-daily-report.pdf', html)
        self.assertNotIn('123 Main St', html)
        self.assertIn('[redacted home address]', html)

        jsonld_blocks = re.findall(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            html,
            flags=re.DOTALL,
        )
        jsonld_payloads = [json.loads(block) for block in jsonld_blocks]
        jsonld_types = {payload.get('@type') for payload in jsonld_payloads}
        self.assertIn('ItemPage', jsonld_types)
        self.assertIn('BreadcrumbList', jsonld_types)

    def test_record_source_uses_source_pdf_preview_budget(self) -> None:
        _, record_id = self._seed_public_report()
        counts = {'day': 1, 'week': 1}

        with mock.patch.object(app_module, 'preview_allowed', return_value=(True, counts)) as allowed:
            response = app_module.app.test_client().get(f'/record/{record_id}/source')

        self.assertEqual(response.status_code, 200)
        self.assertIn('Original agency PDF', response.get_data(as_text=True))
        allowed.assert_called_once_with(resource_type='source_pdf', resource_id=record_id)

    def test_record_source_redirects_when_preview_budget_is_exhausted(self) -> None:
        _, record_id = self._seed_public_report()
        counts = {'day': 3, 'week': 5}

        with mock.patch.object(app_module, 'preview_allowed', return_value=(False, counts)):
            response = app_module.app.test_client().get(
                f'/record/{record_id}/source',
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], f'/record/{record_id}')

    def test_missing_record_source_does_not_consume_preview(self) -> None:
        with mock.patch.object(app_module, 'preview_allowed') as allowed:
            response = app_module.app.test_client().get('/record/999999/source')

        self.assertEqual(response.status_code, 404)
        allowed.assert_not_called()

    def test_sex_offender_county_has_complete_search_metadata(self) -> None:
        conn = app_module.get_db()
        conn.execute(
            """
            INSERT INTO sex_offenders (
                registry_id, full_name, status, address_city, address_county,
                offender_type, updated_at
            ) VALUES (?, ?, 'active', ?, ?, ?, ?)
            """,
            (
                'seo-test-registrant',
                'Example Registrant',
                'Great Falls',
                'Cascade',
                'Violent',
                '2026-09-05 10:00:00',
            ),
        )
        conn.commit()
        conn.close()

        response = app_module.app.test_client().get('/sex-offender-updates/cascade')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            '<title>Cascade County Violent and Sexual Offender Registry | Montana Blotter</title>',
            html,
        )
        self.assertIn(
            '<link rel="canonical" href="https://mtblotter.com/sex-offender-updates/cascade">',
            html,
        )
        self.assertIn('Current violent and sexual offender registry information', html)
        jsonld_blocks = re.findall(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            html,
            flags=re.DOTALL,
        )
        for block in jsonld_blocks:
            json.loads(block)

    def test_legacy_booking_filter_redirects_to_canonical_hub(self) -> None:
        response = app_module.app.test_client().get(
            '/blotter?type=bookings&county=Cascade',
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers['Location'], '/jail-bookings')

    def test_sitemap_index_shards_large_sections_and_skips_empty_maps(self) -> None:
        for _ in range(3):
            self._seed_public_report()

        conn = app_module.get_db()
        for index in range(3):
            conn.execute(
                """
                INSERT INTO jail_bookings (
                    county_slug, county_name, facility_name, person_name,
                    booking_status, is_current, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, 'current', 1, ?, ?)
                """,
                (
                    'cascade',
                    'Cascade',
                    'Cascade County Detention Center',
                    f'Example Booking {index}',
                    f'2026-09-05 10:0{index}:00',
                    f'2026-09-05 10:0{index}:00',
                ),
            )
        conn.commit()
        conn.close()

        previous_limit = app_module.SITEMAP_URL_LIMIT
        app_module.SITEMAP_URL_LIMIT = 2
        try:
            client = app_module.app.test_client()
            index_response = client.get('/sitemap.xml')
            index_xml = index_response.get_data(as_text=True)
            records_page_two = client.get('/sitemap-records-2.xml')
            bookings_page_two = client.get('/sitemap-bookings-2.xml')
            records_page_three = client.get('/sitemap-records-3.xml')
        finally:
            app_module.SITEMAP_URL_LIMIT = previous_limit

        self.assertEqual(index_response.status_code, 200)
        self.assertIn('/sitemap-records-2.xml', index_xml)
        self.assertIn('/sitemap-bookings-2.xml', index_xml)
        self.assertNotIn('/sitemap-seo.xml', index_xml)
        self.assertNotIn('/sitemap-images.xml', index_xml)
        self.assertEqual(records_page_two.status_code, 200)
        self.assertEqual(bookings_page_two.status_code, 200)
        self.assertEqual(records_page_three.status_code, 404)

    def test_pending_post_and_records_are_not_public(self) -> None:
        post_id, record_id = self._seed_public_report(audit_status='pending')

        client = app_module.app.test_client()
        post_response = client.get(f'/post/{post_id}')
        record_response = client.get(f'/record/{record_id}')

        self.assertEqual(post_response.status_code, 404)
        self.assertEqual(record_response.status_code, 404)

    def test_missing_route_uses_public_theme_shell(self) -> None:
        client = app_module.app.test_client()
        response = client.get('/this-route-does-not-exist')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 404)
        self.assertIn('public-redesign.css', html)
        self.assertIn('public-error-card', html)
        self.assertIn('Record Not Found', html)

    def test_blog_index_renders_block_link_for_posts(self) -> None:
        slug = self._seed_blog_post(slug='montana-weekly-county-digest-test-link')

        client = app_module.app.test_client()
        response = client.get('/blog')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(f'href="/blog/{slug}" class="public-card-link"', html)
        self.assertIn('Read more', html)

    def test_patterns_page_renders_block_link_for_latest_digest(self) -> None:
        slug = self._seed_blog_post(slug='montana-weekly-county-digest-patterns-link')

        client = app_module.app.test_client()
        response = client.get('/patterns')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(f'href="/blog/{slug}" class="public-card-link"', html)

    def test_pattern_county_page_renders_without_duplicate_canonical_url_error(self) -> None:
        self._seed_public_report()

        client = app_module.app.test_client()
        response = client.get('/patterns/theft-and-burglary/yellowstone')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Browse theft and burglary records in Yellowstone County', html)
        self.assertIn(
            '<link rel="canonical" href="https://mtblotter.com/patterns/theft-and-burglary/yellowstone">',
            html,
        )


if __name__ == '__main__':
    unittest.main()
