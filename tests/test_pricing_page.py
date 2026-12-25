import os
import tempfile
import unittest

import app as app_module
import config
import init_db


class PricingPageTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix='mb-pricing-', suffix='.db')
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH

        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config['TESTING'] = True

        init_db.migrate()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = config.DB_PATH
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_pricing_page_monthly_buttons_use_checkout_links(self) -> None:
        # The pricing redesign routes subscriptions through the internal
        # Stripe checkout flow (/checkout/<plan>?interval=...) instead of
        # embedding raw buy.stripe.com links. Signed-out visitors are first
        # sent through /register?next=... pointing at the same checkout URL.
        client = app_module.app.test_client()
        response = client.get('/pricing')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('/checkout/plus', html)
        self.assertIn('/checkout/pro', html)
        self.assertEqual(html.count('interval%3Dmonthly'), 2)
        self.assertIn('/login?next=/pricing', html)

    def test_plans_redirects_to_canonical_pricing(self) -> None:
        client = app_module.app.test_client()
        response = client.get('/plans', follow_redirects=False)
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers['Location'], '/pricing')

    def test_pricing_page_uses_current_tier_prices(self) -> None:
        client = app_module.app.test_client()
        html = client.get('/pricing').get_data(as_text=True)
        self.assertIn('>$7.99<', html)
        self.assertIn('>$26<', html)
        self.assertNotIn('$19.99', html)
        self.assertNotIn('$5.99', html)

    def test_pricing_page_explains_warrant_only_add_on(self) -> None:
        client = app_module.app.test_client()
        html = client.get('/pricing').get_data(as_text=True)
        self.assertEqual(html.count('/wanted/subscribe'), 1)
        self.assertIn('Warrant-only access', html)
        self.assertIn('$3.99/week', html)
        self.assertIn('$12/month', html)
        self.assertIn('$99/year', html)
        self.assertIn('Pro includes warrant access; Plus does not', html)

        wanted = client.get('/wanted/subscribe').get_data(as_text=True)
        self.assertIn('this page is for warrant-only access', wanted)
        self.assertIn('/pricing', wanted)
        self.assertIn('$99/year', wanted)


if __name__ == '__main__':
    unittest.main()