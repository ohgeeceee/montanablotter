import sqlite3
import unittest

from services.case_lifecycle.conweb import link_offender_to_case, parse_offender_results
from services.case_lifecycle.identity import names_compatible, split_person_name
from services.case_lifecycle.matcher import match_booking_to_case
from services.case_lifecycle.pipeline import (
    build_case_lifecycles,
    case_lifecycle_index_context,
    ensure_case_lifecycle_schema,
)


BASE_SCHEMA = """
CREATE TABLE court_cases (
    id INTEGER PRIMARY KEY,
    case_number TEXT,
    defendant_name TEXT,
    is_criminal INTEGER DEFAULT 0,
    charges_text TEXT,
    original_court TEXT,
    original_case_number TEXT,
    filed_date TEXT,
    date_of_birth TEXT,
    disposition TEXT,
    sentence_date TEXT,
    sentence_text TEXT,
    source_url TEXT
);
CREATE TABLE jail_bookings (
    id INTEGER PRIMARY KEY,
    person_name TEXT,
    county_name TEXT,
    booking_at TEXT,
    booking_number TEXT,
    charges_summary TEXT,
    date_of_birth TEXT,
    source_url TEXT
);
"""


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(BASE_SCHEMA)
    ensure_case_lifecycle_schema(conn)
    return conn


def _case(**overrides):
    row = {
        "id": 1,
        "case_number": "DA 24-0392",
        "defendant_name": "Michael Arthur Smith",
        "is_criminal": 1,
        "charges_text": "Assault-Partner/Family 45-5-206",
        "original_court": "Lewis & Clark County District Court",
        "original_case_number": "ADC 22-585",
        "filed_date": "2022-03-15",
        "date_of_birth": "1980-01-02",
        "disposition": "affirmed",
        "sentence_date": None,
        "sentence_text": None,
        "source_url": "https://example.test/case",
    }
    row.update(overrides)
    return row


def _booking(**overrides):
    row = {
        "id": 10,
        "person_name": "Smith, Michael Arthur",
        "county_name": "Lewis and Clark",
        "booking_at": "2022-03-01 10:00:00",
        "booking_number": "22-585",
        "charges_summary": "45-5-206(1)(a) Partner or Family Member Assault",
        "date_of_birth": "1980-01-02",
        "source_url": "https://example.test/booking",
    }
    row.update(overrides)
    return row


class IdentityTests(unittest.TestCase):
    def test_comma_and_plain_name_formats_match(self):
        a = split_person_name("Smith, Michael Arthur")
        b = split_person_name("Michael Arthur Smith")
        self.assertTrue(names_compatible(a, b)[0])

    def test_middle_initial_matches_full_middle_name(self):
        a = split_person_name("Smith, Michael A")
        b = split_person_name("Michael Arthur Smith")
        self.assertTrue(names_compatible(a, b)[0])

    def test_different_last_names_reject(self):
        a = split_person_name("Smith, Michael")
        b = split_person_name("Jones, Michael")
        self.assertFalse(names_compatible(a, b)[0])


class MatcherTests(unittest.TestCase):
    def test_high_confidence_with_dob_county_date_and_charges(self):
        result = match_booking_to_case(_booking(), _case())
        self.assertEqual(result["confidence"], "high")
        self.assertGreaterEqual(result["score"], 85)
        self.assertIn("date of birth matches", result["reasons"])

    def test_dob_mismatch_rejects(self):
        result = match_booking_to_case(
            _booking(date_of_birth="1980-01-02"),
            _case(date_of_birth="1981-01-02"),
        )
        self.assertEqual(result["confidence"], "rejected")

    def test_name_only_is_low(self):
        result = match_booking_to_case(
            _booking(person_name="Smith, Test", date_of_birth=None, booking_at=None,
                     booking_number="999999", county_name="Gallatin",
                     charges_summary="DUI traffic stop"),
            _case(defendant_name="Test Smith", filed_date=None, date_of_birth=None,
                 charges_text="Tax filing fraud"),
        )
        self.assertEqual(result["confidence"], "low")


class PipelineTests(unittest.TestCase):
    def test_high_link_creates_events_and_public_context(self):
        conn = _conn()
        conn.execute(
            """
            INSERT INTO court_cases
                (id, case_number, defendant_name, is_criminal, charges_text,
                 original_court, original_case_number, filed_date, date_of_birth,
                 disposition, sentence_date, sentence_text, source_url)
            VALUES (1, 'DA 24-0392', 'Michael Arthur Smith', 1, 'Assault 45-5-206',
                    'Lewis & Clark County District Court', 'ADC 22-585', '2022-03-15',
                    '1980-01-02', 'affirmed', NULL, NULL, 'https://example.test/case')
            """
        )
        conn.execute(
            """
            INSERT INTO jail_bookings
                (id, person_name, county_name, booking_at, booking_number,
                 charges_summary, date_of_birth, source_url)
            VALUES (10, 'Smith, Michael Arthur', 'Lewis and Clark', '2022-03-01 10:00:00',
                    '22-585', '45-5-206(1)(a) Partner or Family Member Assault',
                    '1980-01-02', 'https://example.test/booking')
            """
        )
        conn.commit()

        stats = build_case_lifecycles(conn)
        self.assertEqual(stats["verified"], 1)
        self.assertEqual(stats["review"], 0)

        links = conn.execute(
            "SELECT confidence, status, score FROM case_lifecycle_links WHERE case_id = 1"
        ).fetchall()
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["status"], "verified")
        self.assertEqual(links[0]["confidence"], "high")

        events = conn.execute(
            "SELECT event_type FROM case_lifecycle_events WHERE case_id = 1 ORDER BY event_type"
        ).fetchall()
        types = {row["event_type"] for row in events}
        self.assertEqual(types, {"booking", "disposition", "filing"})

        context = case_lifecycle_index_context(conn)
        self.assertEqual(context["coverage"]["verified_links"], 1)
        self.assertEqual(len(context["verified"]), 1)
        conn.close()

    def test_name_only_is_not_published_without_review(self):
        conn = _conn()
        conn.execute(
            """
            INSERT INTO court_cases
                (id, case_number, defendant_name, is_criminal, charges_text,
                 original_court, original_case_number, filed_date, date_of_birth,
                 disposition, sentence_date, sentence_text, source_url)
            VALUES (2, 'DA 24-9999', 'Test Smith', 1, 'Tax filing fraud',
                    'Gallatin County District Court', 'DC 1-1', NULL, NULL,
                    NULL, NULL, NULL, NULL)
            """
        )
        conn.execute(
            """
            INSERT INTO jail_bookings
                (id, person_name, county_name, booking_at, booking_number,
                 charges_summary, date_of_birth)
            VALUES (20, 'Smith, Test', 'Gallatin', '2024-01-01 00:00:00',
                    '999999', 'DUI traffic stop', NULL)
            """
        )
        conn.commit()

        stats = build_case_lifecycles(conn)
        self.assertEqual(stats["verified"], 0)
        self.assertEqual(stats["review"], 0)
        self.assertEqual(stats["low_skipped"], 1)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) AS n FROM case_lifecycle_links").fetchone()["n"],
            0,
        )
        conn.close()


class ConWebParserTests(unittest.TestCase):
    def test_parses_doc_id_rows(self):
        rows = parse_offender_results("DOC 1234567\nStatus: Incarcerated")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["doc_id"], "1234567")

    def test_no_results_is_empty(self):
        self.assertEqual(parse_offender_results("No offenders found."), [])


class ConWebLinkTests(unittest.TestCase):
    def test_same_dob_is_high(self):
        case = {"defendant_name": "John Doe", "date_of_birth": "1980-01-02"}
        offender = {"doc_id": "1234567", "full_name": "John Doe", "date_of_birth": "1980-01-02"}
        result = link_offender_to_case(case, offender)
        self.assertEqual(result["confidence"], "high")

    def test_name_only_is_medium(self):
        case = {"defendant_name": "John Doe", "date_of_birth": None}
        offender = {"doc_id": "1234567", "full_name": "John Doe", "date_of_birth": None}
        result = link_offender_to_case(case, offender)
        self.assertEqual(result["confidence"], "medium")


if __name__ == "__main__":
    unittest.main()