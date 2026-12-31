"""Tests for the Park County rendered-roster fallback.

Park's page is CSS-laid-out (not a table) and sits behind a Cloudflare
challenge, so the static fetch returns nothing and the roster is rendered in
Chromium and parsed from text. These tests cover both the text parser and the
fallback trigger without launching a browser.
"""
from __future__ import annotations

import sys
import unittest
from unittest import mock

sys.path.insert(0, "/opt/montanablotter")

from services.ingestion.roster_generic import (  # noqa: E402
    _looks_like_challenge,
    _records_from_park_text,
    fetch_park_bookings,
)

URL = "https://www.parkcounty.org/Government-Departments/Sheriff-s-Office/Inmates-Housed/"

RENDERED = """INMATE ROSTER

List of Inmates currently housed in the Park County Detention Center

INMATE


CHARGE/BOND


HOLDING AGENCY/ ARREST DATE


Borquez, Isaiah

Felony Probation Violation

$2,500 Bond (District Court)

SO / 11-19-2026


Brennan, Kevin

Felony Warrant for Failure to Appear

$10,000 Bond TBA (Justice Court)

MHP / 12-24-2026


Cain, Michael

Hold For Montana Department Of Corrections

No Bond (DOC)

DOC / 12-13-2026


Zimmerman, Leif

Misdemeanor Driving Without Insurance

$500 Bond (City Court)

PD / 12-11-2026
"""

CHALLENGE = """<html><head><title>Just a moment...</title></head>
<body><script src="/_/challenge-platform/"></script></body></html>"""


class ParkTextParserTests(unittest.TestCase):
    def test_parses_rendered_entries(self):
        records = _records_from_park_text(RENDERED, URL)
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0].person_name, "Isaiah Borquez")
        self.assertEqual(records[0].booking_at, "2026-11-19 00:00:00")
        self.assertIn("Felony Probation Violation", records[0].charges_summary)
        self.assertIn("SO / 11-19-2026", records[0].charges_summary)
        self.assertEqual(records[1].person_name, "Kevin Brennan")
        self.assertIn("MHP / 12-24-2026", records[1].charges_summary)
        self.assertEqual(records[2].person_name, "Michael Cain")
        self.assertEqual(records[3].person_name, "Leif Zimmerman")
        self.assertIn("PD / 12-11-2026", records[3].charges_summary)

    def test_incomplete_trailing_block_is_dropped(self):
        text = RENDERED + """
Somebody, Incomplete

No Agency Line Here
"""
        records = _records_from_park_text(text, URL)
        self.assertEqual(len(records), 4)
        self.assertNotIn("Incomplete", [r.person_name for r in records])

    def test_names_are_unique(self):
        records = _records_from_park_text(RENDERED + RENDERED, URL)
        ids = [r.source_record_id for r in records]
        self.assertEqual(len(ids), len(set(ids)))


class ParkFallbackTriggerTests(unittest.TestCase):
    def test_challenge_page_falls_back_to_browser(self):
        fake_response = mock.Mock(text=CHALLENGE, status_code=200)
        with mock.patch(
            "services.ingestion.roster_generic.fetch_url", return_value=fake_response
        ), mock.patch(
            "services.ingestion.roster_generic._fetch_park_rendered_text",
            return_value=RENDERED,
        ) as rendered:
            records = fetch_park_bookings(URL)
        self.assertEqual(len(records), 4)
        rendered.assert_called_once_with(URL)

    def test_normal_empty_page_does_not_use_browser(self):
        fake_response = mock.Mock(text="<html><body>Nothing here</body></html>", status_code=200)
        with mock.patch(
            "services.ingestion.roster_generic.fetch_url", return_value=fake_response
        ), mock.patch(
            "services.ingestion.roster_generic._fetch_park_rendered_text"
        ) as rendered:
            records = fetch_park_bookings(URL)
        self.assertEqual(records, [])
        rendered.assert_not_called()

    def test_challenge_detector(self):
        self.assertTrue(_looks_like_challenge(CHALLENGE))
        self.assertFalse(_looks_like_challenge("<html><body>Inmate Roster</body></html>"))


if __name__ == "__main__":
    unittest.main()
