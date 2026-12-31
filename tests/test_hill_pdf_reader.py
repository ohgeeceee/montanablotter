"""Tests for the text-based Hill County PDF roster reader."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.ingestion.fetchers.havre_inmate import (  # noqa: E402
    _hill_pdf_row_to_record,
    _normalize_hill_pdf_date,
    _parse_hill_pdf_document_date,
)


class HillPdfDateTests(unittest.TestCase):
    def test_compact_mm_ddyy(self) -> None:
        self.assertEqual(
            _normalize_hill_pdf_date("05 2425"),
            "2025-05-24 00:00:00",
        )

    def test_compact_no_space(self) -> None:
        self.assertEqual(
            _normalize_hill_pdf_date("060425"),
            "2025-06-04 00:00:00",
        )

    def test_slash_date(self) -> None:
        self.assertEqual(
            _normalize_hill_pdf_date("10/05/26"),
            "2026-10-05 00:00:00",
        )

    def test_ambiguous_cell_is_not_guessed(self) -> None:
        # The 2026-12-18 PDF contains "1011 826" for row 17; guessing a
        # date here would silently invent a booking timestamp.
        self.assertIsNone(_normalize_hill_pdf_date("1011 826"))

    def test_blank(self) -> None:
        self.assertIsNone(_normalize_hill_pdf_date(""))


class HillPdfDocumentDateTests(unittest.TestCase):
    def test_weekday_header(self) -> None:
        text = (
            "Hill County Detention Center Inmate Population List\n"
            "\n"
            "Friday, December 18, 2026"
        )
        self.assertEqual(_parse_hill_pdf_document_date(text), "2026-12-18")

    def test_missing_header(self) -> None:
        self.assertIsNone(_parse_hill_pdf_document_date("no date here"))


class HillPdfRowTests(unittest.TestCase):
    def test_wrapped_name_and_charges(self) -> None:
        row = [
            "2.",
            "06 0425",
            "CHAPMAN, \nMAURYONNA",
            "F",
            "DISTRICT WARRANT-ATTEMPTED HOMICIDE (F), CRIMINAL ENDANGERMENT (F), \n"
            "ASSAULT, DUI1ST DC-21-2025-0033",
            "DOC/25 YEARS",
        ]
        record = _hill_pdf_row_to_record(
            row,
            source_path=Path("JAILROSTER.pdf"),
            row_idx=2,
            roster_date="2026-12-18",
        )
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.person_name, "Chapman, Mauryonna")
        self.assertEqual(record.booking_at, "2025-06-04 00:00:00")
        self.assertIn("Bond DOC/25 YEARS", record.charges_summary)
        self.assertNotIn(",;", record.charges_summary)
        self.assertEqual(
            record.source_record_id,
            "hill-pdf:2026-12-18:r2:chapman-mauryonna",
        )

    def test_ambiguous_date_keeps_row_with_null_booking(self) -> None:
        row = ["17.", "1011 826", "LAMERE, DUSTIN", "M", "OBSTRUCTING", "MHP/ $10,000"]
        record = _hill_pdf_row_to_record(
            row,
            source_path=Path("JAILROSTER.pdf"),
            row_idx=17,
            roster_date="2026-12-18",
        )
        self.assertIsNotNone(record)
        assert record is not None
        self.assertIsNone(record.booking_at)
        self.assertEqual(record.person_name, "Lamere, Dustin")


if __name__ == "__main__":
    unittest.main()