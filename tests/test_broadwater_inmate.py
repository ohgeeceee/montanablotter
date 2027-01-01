"""Tests for services.ingestion.fetchers.broadwater_inmate."""

import unittest
from unittest import mock

from services.ingestion.fetchers import broadwater_inmate as fetcher


CARD_ONE = """
<div class="column medium-6 inmate_div">
  <div class="column large-4 cell inmate_mugshot">
    <img src="/common/images/pna.gif" alt="Mugshot of SLAMAN, TODD">
  </div>
  <div class="column large-8 cell inmate_data">
    <div class="row"><strong class="ptitles" style="float:left;">SLAMAN, TODD </strong></div>
    <div class="row">
      <div class="cell text2"><strong class="inmate_data_bold">Booking #:</strong></div>
      <div class="cell inmate_data_content"><span class="text2">03308</span></div>
    </div>
    <div class="row">
      <div class="cell text2"><strong class="inmate_data_bold">Booking Date:</strong></div>
      <div class="cell inmate_data_content"><span class="text2">03-03-2026 - 3:52 pm</span></div>
    </div>
    <div class="row">
      <div class="cell text2"><strong class="inmate_data_bold">Charges:</strong></div>
      <div class="cell inmate_data_content"><span class="text2">DOC<br>46-23-1012 - Probation Violation<br></span></div>
    </div>
    <div class="row">
      <div class="cell text2 text2"><strong class="inmate_data_bold">Bond:</strong></div>
      <div class="cell inmate_data_content"><span class="text2">$0.00</span></div>
    </div>
    <div class="row"><div class="cell" style="float:left; width:180px;">
      <em><a href="roster_view.php?booking_num=03308"><strong>View Profile &gt;&gt;&gt;</strong></a></em>
    </div></div>
  </div>
</div>
"""

CARD_TWO = """
<div class="column medium-6 inmate_div">
  <div class="column large-4 cell inmate_mugshot">
    <img src="/common/images/pna.gif" alt="Mugshot of ESTRADA JUAREZ, RUBEN M">
  </div>
  <div class="column large-8 cell inmate_data">
    <div class="row"><strong class="ptitles" style="float:left;">ESTRADA JUAREZ, RUBEN M</strong></div>
    <div class="row">
      <div class="cell text2"><strong class="inmate_data_bold">Booking #:</strong></div>
      <div class="cell inmate_data_content"><span class="text2">03299</span></div>
    </div>
    <div class="row">
      <div class="cell text2"><strong class="inmate_data_bold">Booking Date:</strong></div>
      <div class="cell inmate_data_content"><span class="text2">03-02-2026 - 3:38 am</span></div>
    </div>
    <div class="row">
      <div class="cell text2"><strong class="inmate_data_bold">Charges:</strong></div>
      <div class="cell inmate_data_content"><span class="text2">46-23-1012 - Probation And Parole Detention For Probation Violation<br>61-8-356(1) - Leaving Vehicle On Highway Right-Of-Way Over 48 Hours<br></span></div>
    </div>
    <div class="row">
      <div class="cell text2 text2"><strong class="inmate_data_bold">Bond:</strong></div>
      <div class="cell inmate_data_content"><span class="text2">Bond amount unavailable</span></div>
    </div>
  </div>
</div>
"""


class BroadwaterInmateParserTests(unittest.TestCase):
    def test_parse_roster_page_cards(self) -> None:
        html = CARD_ONE + CARD_TWO
        rows = fetcher._parse_roster_page(
            html, "https://www.broadwatercountysheriff.org/roster.php"
        )

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].person_name, "Slaman, Todd")
        self.assertEqual(rows[0].booking_number, "03308")
        self.assertEqual(rows[0].booking_at, "2026-03-03 15:52:00")
        self.assertIn("DOC", rows[0].charges_summary)
        self.assertIn("Probation Violation", rows[0].charges_summary)
        self.assertIn("Bond $0.00", rows[0].charges_summary)

        self.assertEqual(rows[1].person_name, "Estrada Juarez, Ruben M")
        self.assertEqual(rows[1].booking_number, "03299")
        self.assertEqual(rows[1].booking_at, "2026-03-02 03:38:00")
        self.assertIn("Leaving Vehicle On Highway", rows[1].charges_summary)
        self.assertIn("Bond amount unavailable", rows[1].charges_summary)

    def test_page_urls_drops_released_and_sort(self) -> None:
        html = """
        <a href="roster.php">1</a>
        <a href="roster.php?grp=20">2</a>
        <a href="roster.php?grp=40">4</a>
        <a href="roster.php?released=1">Released</a>
        <a href="roster.php?sort=1">Oldest</a>
        """
        urls = fetcher._page_urls(
            html, "https://www.broadwatercountysheriff.org/roster.php"
        )
        self.assertEqual(
            urls,
            [
                "https://www.broadwatercountysheriff.org/roster.php",
                "https://www.broadwatercountysheriff.org/roster.php?grp=20",
                "https://www.broadwatercountysheriff.org/roster.php?grp=40",
            ],
        )


class BroadwaterInmateFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        fetcher._direct_disabled = False

    def tearDown(self) -> None:
        fetcher._direct_disabled = False

    def test_fetch_page_prefers_direct(self) -> None:
        html = CARD_ONE
        with mock.patch.object(fetcher, "_direct_html", return_value=html), \
             mock.patch.object(fetcher, "_jina_html", side_effect=AssertionError("fallback used")):
            page_html, transport = fetcher._fetch_page(
                "https://www.broadwatercountysheriff.org/roster.php"
            )
        self.assertEqual(transport, "direct")
        self.assertIn("SLAMAN, TODD", page_html)

    def test_fetch_page_falls_back_to_jina(self) -> None:
        with mock.patch.object(fetcher, "_direct_html", side_effect=ConnectionError("blocked")), \
             mock.patch.object(fetcher, "_jina_html", return_value=CARD_ONE) as jina:
            page_html, transport = fetcher._fetch_page(
                "https://www.broadwatercountysheriff.org/roster.php"
            )
        self.assertEqual(transport, "jina")
        self.assertIn("SLAMAN, TODD", page_html)
        jina.assert_called_once_with("https://www.broadwatercountysheriff.org/roster.php")

    def test_fetch_uses_jina_for_all_pages_after_direct_failure(self) -> None:
        page_one = """
        <a href="roster.php?grp=20">2</a>
        <div class="inmate_div">SLAMAN, TODD</div>
        <div class="inmate_div">Booking #:</div>
        <div class="inmate_div">03308</div>
        <div class="inmate_div">Booking Date:</div>
        <div class="inmate_div">03-03-2026 - 3:52 pm</div>
        <div class="inmate_div">Charges:</div>
        <div class="inmate_div">DOC</div>
        <div class="inmate_div">Bond:</div>
        <div class="inmate_div">$0.00</div>
        """
        page_two = """
        <div class="inmate_div">ESTRADA JUAREZ, RUBEN M</div>
        <div class="inmate_div">Booking #:</div>
        <div class="inmate_div">03299</div>
        <div class="inmate_div">Booking Date:</div>
        <div class="inmate_div">03-02-2026 - 3:38 am</div>
        <div class="inmate_div">Charges:</div>
        <div class="inmate_div">DOC</div>
        <div class="inmate_div">Bond:</div>
        <div class="inmate_div">$80000.00</div>
        """
        pages = {
            "https://www.broadwatercountysheriff.org/roster.php": page_one,
            "https://www.broadwatercountysheriff.org/roster.php?grp=20": page_two,
        }

        def fake_direct(url: str) -> str:
            raise ConnectionError("blocked")

        def fake_jina(url: str) -> str:
            return pages[url]

        with mock.patch.object(fetcher, "_direct_html", side_effect=fake_direct), \
             mock.patch.object(fetcher, "_jina_html", side_effect=fake_jina):
            rows = fetcher.fetch_broadwater_bookings(
                "https://www.broadwatercountysheriff.org/roster.php"
            )

        self.assertEqual([r.booking_number for r in rows], ["03308", "03299"])
        self.assertTrue(fetcher._direct_disabled)


if __name__ == "__main__":
    unittest.main()