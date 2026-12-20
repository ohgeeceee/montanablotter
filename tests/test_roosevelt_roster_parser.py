"""Tests for the coordinate-based Roosevelt County roster parser."""

from __future__ import annotations

from services.ingestion.extractors.roosevelt_roster import (
    _claimed_total,
    _parse_age,
    _person_name,
    _parse_rows,
    _tidy_name_part,
)


def _word(text: str, x0: float, top: float, x1: float | None = None) -> dict:
    return {
        "text": text,
        "x0": x0,
        "x1": x1 if x1 is not None else x0 + max(4.0, len(text) * 5.0),
        "top": top,
        "bottom": top + 8.0,
    }


def _image(top: float, width: float = 54.0, height: float = 84.0) -> dict:
    return {
        "x0": 247.2,
        "top": top,
        "x1": 247.2 + width,
        "bottom": top + height,
        "width": width,
        "height": height,
    }


class _FakePage:
    def __init__(self, images, words, height: float = 612.0):
        self.images = images
        self._words = words
        self.height = height

    def extract_words(self):
        return self._words


def test_parse_rows_reads_all_columns_and_ignores_summary():
    page = _FakePage(
        images=[_image(100), _image(200)],
        words=[
            # Row 1: two-line name, wrapped charges, city/ZIP on one line.
            _word("10/06/26", 55.2, 105.0),
            _word("11:15", 88.6, 105.0),
            _word("ARCHDALE-", 145.2, 105.0),
            _word("HERNANDEZ,", 193.6, 105.0),
            _word("MARIA", 145.2, 114.0),
            _word("35", 336.1, 105.0),
            _word("Additional", 367.2, 120.0),
            _word("Hold", 404.6, 120.0),
            _word("for", 423.2, 120.0),
            _word("Fort", 434.8, 120.0),
            _word("WOLF", 511.2, 112.0),
            _word("POINT,", 536.5, 112.0),
            _word("MT", 565.4, 112.0),
            # Row 2: wide mugshot (89pt) and a release-date value.
            _word("11/26/26", 55.2, 205.0),
            _word("20:29", 88.6, 205.0),
            _word("AXELSON,", 145.2, 205.0),
            _word("MICHAEL", 187.4, 205.0),
            _word("59", 336.1, 205.0),
            _word("Charge:", 367.2, 220.0),
            _word("Trenton,", 511.2, 212.0),
            _word("ND", 543.2, 212.0),
            _word("58853", 557.0, 212.0),
            _word("12/31/26", 625.2, 212.0),
            # Trailing summary must not become an inmate row.
            _word("Total", 49.2, 340.0),
            _word("Records:", 83.9, 340.0),
            _word("2", 143.8, 340.0),
        ],
    )

    rows = _parse_rows(page)

    assert len(rows) == 2
    assert rows[0]["booking"] == "10/06/26 11:15"
    assert rows[0]["name"] == "ARCHDALE- HERNANDEZ, MARIA"
    assert rows[0]["age"] == "35"
    assert rows[0]["charges"] == "Additional Hold for Fort"
    assert rows[0]["city"] == "WOLF POINT, MT"
    assert rows[0]["release"] == ""
    assert rows[1]["name"] == "AXELSON, MICHAEL"
    assert rows[1]["age"] == "59"
    assert rows[1]["release"] == "12/31/26"


def test_parse_rows_falls_back_to_booking_date_tokens_without_mugshots():
    page = _FakePage(
        images=[],
        words=[
            _word("10/06/26", 55.2, 100.0),
            _word("11:15", 88.6, 100.0),
            _word("SMITH,", 145.2, 100.0),
            _word("JANE", 180.0, 100.0),
            _word("40", 336.1, 100.0),
            _word("Theft", 367.2, 115.0),
            _word("BILLINGS, MT 59101", 511.2, 110.0),
            _word("11/26/26", 55.2, 200.0),
            _word("20:29", 88.6, 200.0),
            _word("DOE,", 145.2, 200.0),
            _word("RICH", 180.0, 200.0),
            _word("33", 336.1, 200.0),
            _word("Warrant", 367.2, 215.0),
            _word("POPLAR, MT 59255", 511.2, 210.0),
        ],
    )

    rows = _parse_rows(page)

    assert len(rows) == 2
    assert rows[0]["name"] == "SMITH, JANE"
    assert rows[0]["age"] == "40"
    assert rows[1]["name"] == "DOE, RICH"
    assert rows[1]["city"] == "POPLAR, MT 59255"


def test_person_name_normalises_hyphens_and_suffixes():
    assert _person_name("ARCHDALE- HERNANDEZ, MARIA") == "Archdale-Hernandez, Maria"
    assert _person_name("SMITH, JR") == "Smith, Jr"
    assert _person_name("RIVERA, MARIA J.") == "Rivera, Maria J."


def test_ocr_table_artifact_is_trimmed():
    assert _tidy_name_part("MARIA =") == "Maria"
    assert _tidy_name_part("ARCHDALE- HERNANDEZ") == "Archdale-Hernandez"


def test_claimed_total_extraction():
    assert _claimed_total("Total Records: 48") == 48
    assert _claimed_total("no total here") is None


def test_age_and_booking_parsing():
    assert _parse_age("35") == 35
    assert _parse_age("") is None
    assert _parse_age("n/a") is None


def test_single_token_row_is_kept_with_empty_optional_cells():
    rows = _parse_rows(
        _FakePage([], [_word("10/06/26", 55, 100), _word("11:15", 88, 100)])
    )
    assert len(rows) == 1
    assert rows[0]["booking"] == "10/06/26 11:15"
    assert rows[0]["name"] == ""