"""Tests for the growth-page upgrades: comparison table, guarantee, county CTA, and public Pro page."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import app as app_module
import config
import init_db


class GrowthPageTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(prefix="mb-growth-", suffix=".db")
        os.close(fd)
        self.previous_db_path = config.DB_PATH
        self.previous_init_db_path = init_db.DB_PATH
        self.previous_app_db_path = app_module.config.DB_PATH
        config.DB_PATH = self.db_path
        init_db.DB_PATH = self.db_path
        app_module.config.DB_PATH = self.db_path
        app_module.app.config["TESTING"] = True
        init_db.init_database()
        init_db.migrate()

    def tearDown(self) -> None:
        config.DB_PATH = self.previous_db_path
        init_db.DB_PATH = self.previous_init_db_path
        app_module.config.DB_PATH = self.previous_app_db_path
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_pricing_has_comparison_and_guarantee(self) -> None:
        response = app_module.app.test_client().get("/pricing")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Compare what each plan includes", html)
        self.assertIn("14-day money-back guarantee", html)
        self.assertIn("Warrant Access", html)
        self.assertIn('href="/referral"', html)

    def test_pro_page_is_public_with_guarantee_and_correct_schema_price(self) -> None:
        response = app_module.app.test_client().get("/pro")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("14-day money-back guarantee", html)
        self.assertIn('"lowPrice": "26"', html)
        self.assertIn('"highPrice": "260"', html)
        self.assertIn('/checkout/pro?interval=monthly&trial_days=7', html)
        self.assertIn('Start a 7-day Pro trial', html)
        self.assertIn('href="/business"', html)


    def test_business_page_and_lead_form(self) -> None:
        client = app_module.app.test_client()
        page = client.get("/business")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Business / Team / API", html)
        self.assertIn('id="lead-form"', html)
        self.assertIn('name="package_interest"', html)

        response = client.post(
            "/business",
            data={
                "name": "Test Analyst",
                "firm": "Test Newsroom",
                "email": "test@example.com",
                "phone": "555-0100",
                "county": "Missoula",
                "package_interest": "Newsroom",
                "message": "Need 3 seats and API access.",
            },
        )
        self.assertEqual(response.status_code, 201)
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT product, firm_or_agency, email, county, package_interest, message, source FROM advertise_sales_leads"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "business")
        self.assertEqual(row[1], "Test Newsroom")
        self.assertEqual(row[2], "test@example.com")
        self.assertEqual(row[3], "Missoula")
        self.assertEqual(row[4], "Newsroom")
        self.assertIn("API access", row[5])
        self.assertEqual(row[6], "business_landing")


    def test_referral_page_and_form(self) -> None:
        client = app_module.app.test_client()
        page = client.get("/referral")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Refer a friend", page.get_data(as_text=True))
        response = client.post(
            "/referral",
            data={
                "referrer_name": "Test Referrer",
                "referrer_email": "referrer@example.com",
                "friend_name": "Test Friend",
                "friend_email": "friend@example.com",
                "county": "Missoula",
                "message": "They work on investigations.",
            },
        )
        self.assertEqual(response.status_code, 201)
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT referrer_name, referrer_email, friend_name, friend_email, county, source FROM referral_leads"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "Test Referrer")
        self.assertEqual(row[1], "referrer@example.com")
        self.assertEqual(row[2], "Test Friend")
        self.assertEqual(row[3], "friend@example.com")
        self.assertEqual(row[4], "Missoula")
        self.assertEqual(row[5], "referral_page")

    def test_county_page_has_upgrade_band(self) -> None:
        response = app_module.app.test_client().get("/county/missoula")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Stay on top of Missoula news and history", html)
        self.assertIn('data-funnel="plan_cta_click" data-funnel-source="county_plus"', html)

    def test_record_upgrade_prompt_chooses_pro_after_twelve_months(self) -> None:
        old = {'date': '2020-01-01'}
        recent = {'date': '2026-12-27'}
        malformed = {'date': 'not-a-date'}
        self.assertEqual(app_module._upgrade_plan_for_record(old), 'pro')
        self.assertEqual(app_module._upgrade_plan_for_record(recent), 'plus')
        self.assertEqual(app_module._upgrade_plan_for_record(malformed), 'plus')
        self.assertEqual(app_module._upgrade_cta_for_record(old), '/checkout/pro?interval=monthly')
        self.assertIn('older than 12 months', app_module._upgrade_reason_for_record(old))
        self.assertIn('Plus keeps 12 months', app_module._upgrade_reason_for_record(recent))
