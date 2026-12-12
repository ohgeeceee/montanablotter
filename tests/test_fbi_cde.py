import json
import sqlite3

import pytest

from services.ingestion.fetchers import fbi_cde


def _payload(offenses: int, clearances: int, agency: str, months: int = 12) -> dict:
    actuals = {
        f"{agency} Offenses": {f"{m:02d}-2024": offenses for m in range(1, months + 1)},
        f"{agency} Clearances": {f"{m:02d}-2024": clearances for m in range(1, months + 1)},
    }
    return {"offenses": {"actuals": actuals}, "cde_properties": {}}


AGENCIES = {
    "TEST": [
        {
            "ori": "MT0000000",
            "agency_name": "Test County Sheriff's Office",
            "agency_type": "County",
            "counties": "TEST",
            "is_nibrs": True,
        },
        {
            "ori": "MT0000100",
            "agency_name": "Test City Police Department",
            "agency_type": "City",
            "counties": "TEST",
            "is_nibrs": True,
        },
        {
            "ori": "MT0000200",
            "agency_name": "Non-NIBRS Agency",
            "agency_type": "County",
            "counties": "TEST",
            "is_nibrs": False,
        },
    ]
}


def _fake_summary(session, ori, offense, start, end, use_cache=True):
    if ori == "MT0000000":
        if offense == "violent-crime":
            return _payload(10, 4, "Test County Sheriff's Office")
        return _payload(100, 20, "Test County Sheriff's Office")
    return _payload(5, 2, "Test City Police Department")


def test_parse_actuals_flattens_months():
    payload = _payload(10, 4, "Test County Sheriff's Office")
    rows = fbi_cde.parse_actuals(
        payload, "MT0000000", "Test County Sheriff's Office", "TEST",
        "violent", "2026-01-01T00:00:00+00:00",
    )
    assert len(rows) == 12
    assert {r["year"] for r in rows} == {2024}
    assert {r["month"] for r in rows} == set(range(1, 13))
    assert {r["offenses"] for r in rows} == {10}
    assert {r["clearances"] for r in rows} == {4}
    assert {r["offense_class"] for r in rows} == {"violent"}
    assert rows[0]["ori"] == "MT0000000"


def test_aggregate_county_years_sums_agencies():
    rows = [
        {"ori": "A", "agency_name": "A", "county": "TEST", "offense_class": "violent",
         "year": 2024, "month": 1, "offenses": 10, "clearances": 4},
        {"ori": "B", "agency_name": "B", "county": "TEST", "offense_class": "violent",
         "year": 2024, "month": 1, "offenses": 5, "clearances": 2},
        {"ori": "A", "agency_name": "A", "county": "TEST", "offense_class": "property",
         "year": 2024, "month": 1, "offenses": 100, "clearances": 20},
    ]
    rolled = fbi_cde.aggregate_county_years(rows)
    violent = [r for r in rolled if r["offense_class"] == "violent"]
    property_ = [r for r in rolled if r["offense_class"] == "property"]
    assert len(rolled) == 2
    assert violent[0]["offenses"] == 15
    assert violent[0]["clearances"] == 6
    assert violent[0]["agency_count"] == 2
    assert property_[0]["offenses"] == 100
    assert property_[0]["clearances"] == 20
    assert property_[0]["agency_count"] == 1


def test_primary_county_splits_multi_county_values():
    assert fbi_cde._primary_county("BIG HORN,PARK") == "BIG HORN"
    assert fbi_cde._primary_county(" Silver Bow ") == "SILVER BOW"


def test_ingest_writes_county_rollup_and_is_idempotent(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setattr(fbi_cde, "fetch_agencies", lambda session: AGENCIES)
    monkeypatch.setattr(fbi_cde, "fetch_summary", _fake_summary)

    result = fbi_cde.ingest(start=2024, end=2024, db_path=str(db_path), delay=0)
    assert result["series_fetched"] == 4  # 2 NIBRS agencies x 2 offenses
    assert result["failures"] == []

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        agency_rows = conn.execute(
            "SELECT COUNT(*) c FROM crime_stats_agency_month"
        ).fetchone()["c"]
        # 2 agencies x 2 offenses x 12 months
        assert agency_rows == 48

        violent = conn.execute(
            "SELECT offenses, clearances, agency_count FROM crime_stats_county_year "
            "WHERE county='TEST' AND year=2024 AND offense_class='violent'"
        ).fetchone()
        assert violent["offenses"] == 180  # 10/month x 12 + 5/month x 12
        assert violent["clearances"] == 72
        assert violent["agency_count"] == 2

        property_ = conn.execute(
            "SELECT offenses, clearances FROM crime_stats_county_year "
            "WHERE county='TEST' AND year=2024 AND offense_class='property'"
        ).fetchone()
        assert property_["offenses"] == 1260  # 100/month x 12 + 5/month x 12
        assert property_["clearances"] == 264

        # Rollup must equal the agency-month sum exactly.
        mismatches = conn.execute(
            """
            SELECT COUNT(*) c
            FROM crime_stats_county_year c
            LEFT JOIN (
                SELECT county, year, offense_class, SUM(offenses) off, SUM(clearances) clr,
                       COUNT(DISTINCT ori) ags
                FROM crime_stats_agency_month
                GROUP BY county, year, offense_class
            ) a ON a.county=c.county AND a.year=c.year AND a.offense_class=c.offense_class
            WHERE c.offenses != a.off OR c.clearances != a.clr OR c.agency_count != a.ags
            """
        ).fetchone()["c"]
        assert mismatches == 0
    finally:
        conn.close()

    # Re-running the same window must not duplicate or inflate rows.
    result2 = fbi_cde.ingest(start=2024, end=2024, db_path=str(db_path), delay=0)
    assert result2["series_fetched"] == 4
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM crime_stats_agency_month").fetchone()[0] == 48
        assert conn.execute(
            "SELECT COUNT(*) FROM crime_stats_county_year"
        ).fetchone()[0] == 2
    finally:
        conn.close()