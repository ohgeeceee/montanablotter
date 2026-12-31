from services.ingestion.fetchers.cascade_public_viewer import (
    OcrToken,
    _records_from_tokens,
)


def token(text, left, top, width=60, height=20):
    return OcrToken(text, left, top, width, height, 95.0)


def test_records_from_spatial_ocr_tokens():
    width, height = 2600, 2000
    tokens = [
        token("DOE,", 150, 550), token("JANE", 150, 580),
        token("34", 570, 550), token("00123456", 760, 550),
        token("09/03/26", 1020, 550), token("14:20", 1140, 550),
        token("45-1-101", 1320, 550), token("Sample", 1430, 550), token("charge", 1550, 550),
        token("SMITH,", 150, 850), token("JOHN", 150, 880),
        token("41", 570, 850), token("00654321", 760, 850),
        token("09/02/26", 1020, 850), token("08:05", 1140, 850),
        token("61-8-401", 1320, 850), token("Another", 1430, 850), token("charge", 1580, 850),
    ]
    records = _records_from_tokens(
        tokens,
        image_width=width,
        image_height=height,
        source_url="https://example.test/roster",
    )

    assert len(records) == 2
    assert records[0].person_name == "Doe, Jane"
    assert records[0].booking_number == "00123456"
    assert records[0].booking_at == "2026-09-03 14:20:00"
    assert records[0].source_record_id == "cascade:00123456:2026-09-03 14:20:00"
    assert "Sample charge" in records[0].charges_summary
    assert records[1].person_name == "Smith, John"


def test_incomplete_spatial_row_is_rejected():
    tokens = [
        token("DOE,", 150, 550), token("JANE", 150, 580),
        token("09/03/26", 1020, 550), token("14:20", 1140, 550),
    ]
    assert _records_from_tokens(
        tokens,
        image_width=2600,
        image_height=2000,
        source_url="https://example.test/roster",
    ) == []


def test_single_inmate_row_in_top_fifth_is_parsed():
    """The last Cascade page can hold one inmate above the old 0.20 y-floor.

    Regression: that row was dropped, so the final page produced zero records
    and the whole county fetch was retried/failed.
    """
    width, height = 2688, 2100
    top = int(0.12 * height)  # 252: inside the top fifth, below the old floor
    tokens = [
        token("ZAMPICH,", 130, top), token("JUSTIN", 130, top + 30),
        token("34", 600, top),
        token("105827", 800, top),
        token("06/10/26", 1067, top),
        token("14:36", 1180, top + 2),
        token("45-10-103", 1400, top),
        token("Criminal", 1500, top),
        token("Possession", 1620, top),
    ]
    records = _records_from_tokens(
        tokens,
        image_width=width,
        image_height=height,
        source_url="https://example.test/roster",
    )
    assert len(records) == 1
    assert records[0].person_name == "Zampich, Justin"
    assert records[0].booking_number == "105827"
