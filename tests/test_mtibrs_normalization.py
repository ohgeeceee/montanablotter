"""MTIBRS/MCA normalization tests: crosswalk lookup, CAD cleanup, agency resolution,
and idempotent backfill."""

from __future__ import annotations

import json
import sqlite3

import pytest

from services.normalization.backfill import run
from services.normalization.crosswalk import load_crosswalk, load_crosswalk_meta
from services.normalization.normalize import (
    build_vocabulary,
    normalize_record,
    normalize_text,
    resolve_agency,
)
from services.normalization.schema import ensure_normalization_schema


@pytest.fixture(scope="module")
def crosswalk():
    return load_crosswalk()


@pytest.fixture(scope="module")
def vocabulary(crosswalk):
    return build_vocabulary(crosswalk)


def test_crosswalk_is_the_official_v2026_2_extract(crosswalk):
    meta = load_crosswalk_meta()
    assert meta["version"] == "v2026.2"
    assert meta["updated"] == "2026-10-16"
    assert len(crosswalk.rows) == 621
    assert len(crosswalk.codes) == 55
    assert crosswalk.lookup_by_nibrs("13B") is not None
    assert crosswalk.lookup_by_nibrs("90D") is not None


def test_explicit_statute_subsection_and_degree(crosswalk, vocabulary):
    result = normalize_text(
        "45-5-206(1)(c) [2nd] - Partner Or Family Member Assault, "
        "Causing Reasonable Apprehension Of Bodily Injury",
        crosswalk,
        vocabulary,
    )
    assert result.status == "normalized"
    assert result.mca_section == "45-5-206"
    assert result.nibrs_code == "13C"
    assert result.nibrs_category == "Intimidation"

    result = normalize_text("45-5-201(1)(b) - Assault With A Weapon", crosswalk, vocabulary)
    assert result.mca_section == "45-5-201"
    assert result.nibrs_code == "13A"

    result = normalize_text("61-8-1002(1)(a) [1st] - Driving Under The Influence", crosswalk, vocabulary)
    assert result.mca_section == "61-8-1002"
    assert result.nibrs_code == "90D"


def test_theft_subtype_uses_crosswalk_descriptions(crosswalk, vocabulary):
    result = normalize_text(
        "Statute code: 45-6-301(1)[1] - Theft - All Other Larceny - 1st Offense",
        crosswalk,
        vocabulary,
    )
    assert result.mca_section == "45-6-301"
    assert result.nibrs_code == "23H"

    result = normalize_text("45-6-301 - Shoplifting", crosswalk, vocabulary)
    assert result.nibrs_code == "23C"

    result = normalize_text("45-6-301 - Embezzlement", crosswalk, vocabulary)
    assert result.nibrs_code == "270"


def test_cad_typos_and_keyword_inference(crosswalk, vocabulary):
    result = normalize_text("DISORDLY CONDUCT", crosswalk, vocabulary)
    assert result.status == "normalized"
    assert result.mca_section == "45-8-101"
    assert result.nibrs_code == "90C"

    result = normalize_text("ASSLT SIMPLE", crosswalk, vocabulary)
    assert result.mca_section == "45-5-201"
    assert result.nibrs_code == "13B"

    result = normalize_text("DUI", crosswalk, vocabulary)
    assert result.mca_section == "61-8-1002"
    assert result.nibrs_code == "90D"

    result = normalize_text("THEFT", crosswalk, vocabulary)
    assert result.mca_section == "45-6-301"
    assert result.nibrs_code == "23H"


def test_legacy_short_section_uses_offense_hint(crosswalk, vocabulary):
    result = normalize_text("45-6-2 Burglary", crosswalk, vocabulary)
    assert result.mca_section == "45-6-204"
    assert result.nibrs_code == "220"

    result = normalize_text("45-6-2 Criminal Trespass And Burglary", crosswalk, vocabulary)
    assert result.mca_section == "45-6-203"
    assert result.nibrs_code == "90J"


def test_unmapped_informational_text_is_not_guessed(crosswalk, vocabulary):
    result = normalize_text("RFS SPEED, WARN SPEED, CITE NO PROOF", crosswalk, vocabulary)
    assert result.status == "unmapped"
    assert result.nibrs_code is None


def test_agency_resolution_prefers_raw_then_source_then_county(crosswalk, vocabulary):
    result = resolve_agency("Call Type: ASSAULT / Agency: City of Whitefish Police Department", {}, county="Flathead")
    assert result.name == "City of Whitefish Police Department"
    assert result.source == "raw_text"

    # An ambiguous short form is kept, not guessed as a specific agency.
    result = resolve_agency("Agency: BPD", {}, county="Flathead")
    assert result.name == "Flathead County Sheriff's Office"
    assert result.source == "jurisdiction_default"

    result = resolve_agency(
        "no agency here",
        {"facility_name": "Park County Detention Center"},
        county="Park",
    )
    assert result.name == "Park County Detention Center"
    assert result.source == "source_config"

    result = resolve_agency("no agency here", {}, county="Lewis and Clark")
    assert result.name == "Lewis And Clark County Sheriff's Office"
    assert result.source == "jurisdiction_default"

    result = resolve_agency("Holding agency/arrest: PD / 12-11-2026", {}, county="Park")
    assert result.name == "Park Police Department"
    assert result.source == "raw_text"


def _base_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE blotters (id INTEGER PRIMARY KEY, filename TEXT, county TEXT);
        CREATE TABLE records (
            id INTEGER PRIMARY KEY, blotter_id INTEGER, county TEXT,
            incident_type TEXT, incident TEXT, details TEXT, charge_category TEXT
        );
        CREATE TABLE jail_booking_sources (
            id INTEGER PRIMARY KEY, county_slug TEXT, county_name TEXT, facility_name TEXT
        );
        CREATE TABLE jail_bookings (
            id INTEGER PRIMARY KEY, source_id INTEGER, county_slug TEXT,
            county_name TEXT, facility_name TEXT, person_name TEXT,
            charges_summary TEXT, raw_json TEXT, arresting_agency TEXT
        );
        """
    )
    ensure_normalization_schema(conn)
    return conn


def test_backfill_normalizes_and_is_idempotent(tmp_path):
    conn = _base_db(tmp_path / "test.db")
    conn.execute("INSERT INTO blotters VALUES (1, 'whitefish_7136_10-26-log.pdf', 'Flathead')")
    conn.execute(
        "INSERT INTO records (blotter_id, county, incident_type, incident, details) "
        "VALUES (1, 'Flathead', 'ASSAULT', 'ASSLT SIMPLE', 'ASSLT SIMPLE / AGENCY: BPD')"
    )
    conn.execute(
        "INSERT INTO records (blotter_id, county, incident_type, incident, details) "
        "VALUES (1, 'Flathead', 'THEFT', 'THEFT', "
        "'Statute code: 45-6-301(1)[1] - Theft - All Other Larceny - 1st Offense')"
    )
    conn.execute(
        "INSERT INTO records (blotter_id, county, incident_type, incident, details) "
        "VALUES (1, 'Flathead', 'TRAFFIC', 'Roadside', 'RFS SPEED, WARN SPEED, CITE NO PROOF')"
    )
    conn.execute("INSERT INTO jail_booking_sources VALUES (1, 'park', 'Park', 'Park County Detention Center')")
    conn.execute(
        "INSERT INTO jail_bookings "
        "(source_id, county_slug, county_name, facility_name, person_name, charges_summary, raw_json) "
        "VALUES (1, 'park', 'Park', 'Park County Detention Center', 'Doe, Jane', "
        "'Misdemeanor Driving Under The Influence Of Alcohol / Holding agency/arrest: PD / 12-11-2026', '{}')"
    )
    conn.execute(
        "INSERT INTO jail_bookings "
        "(source_id, county_slug, county_name, facility_name, person_name, charges_summary, raw_json) "
        "VALUES (1, 'park', 'Park', 'Park County Detention Center', 'Roe, John', "
        "'Inmate listed on the official county roster.', '{}')"
    )
    conn.commit()

    result = run("all", conn=conn, sample_limit=0)
    assert result["records"]["written"] == 3
    assert result["bookings"]["written"] == 2
    assert result["records"]["status_counts"]["normalized"] == 2
    assert result["records"]["status_counts"]["unmapped"] == 1

    record = conn.execute("SELECT * FROM records WHERE id = 1").fetchone()
    assert record["mca_section"] == "45-5-201"
    assert record["nibrs_code"] == "13B"
    assert record["agency_name"] == "City of Whitefish Police Department"
    assert record["normalization_status"] == "normalized"

    booking = conn.execute("SELECT * FROM jail_bookings WHERE id = 1").fetchone()
    assert booking["mca_section"] == "61-8-1002"
    assert booking["nibrs_code"] == "90D"
    assert booking["agency_name"] == "Park Police Department"
    assert booking["arresting_agency"] == "Park Police Department"

    second = run("all", conn=conn, sample_limit=0)
    assert second["records"]["candidates"] == 0
    assert second["bookings"]["candidates"] == 0
    assert second["records"]["written"] == 0
    assert second["bookings"]["written"] == 0


def test_multiple_statutes_skips_catchall_before_real_category(tmp_path):
    conn = _base_db(tmp_path / "test.db")
    conn.execute(
        "INSERT INTO jail_bookings "
        "(source_id, county_slug, county_name, facility_name, person_name, charges_summary, raw_json) "
        "VALUES (NULL, 'park', 'Park', 'Park County Detention Center', 'Test, Person', "
        "'Charge: 45-5-207 - Criminal Endangerment; "
        "Charge: 61-8-1002(1)(a)FELONY - Driving Under The Influence', '{}')"
    )
    conn.commit()
    result = run("bookings", conn=conn, sample_limit=0)
    assert result["bookings"]["written"] == 1
    row = conn.execute("SELECT mca_section, nibrs_code FROM jail_bookings").fetchone()
    assert row["mca_section"] == "61-8-1002"
    assert row["nibrs_code"] == "90D"


def test_multiple_statutes_prefers_first_mapped(tmp_path):
    conn = _base_db(tmp_path / "test.db")
    conn.execute(
        "INSERT INTO jail_bookings "
        "(source_id, county_slug, county_name, facility_name, person_name, charges_summary, raw_json) "
        "VALUES (NULL, 'park', 'Park', 'Park County Detention Center', 'Test, Person', "
        "'Charge: 61-8-1002(1)(a)FELONY - Driving Under The Influence; "
        "Charge: 45-5-207 - Criminal Endangerment', '{}')"
    )
    conn.commit()
    result = run("bookings", conn=conn, sample_limit=0)
    assert result["bookings"]["written"] == 1
    row = conn.execute("SELECT mca_section, nibrs_code FROM jail_bookings").fetchone()
    assert row["mca_section"] == "61-8-1002"
    assert row["nibrs_code"] == "90D"