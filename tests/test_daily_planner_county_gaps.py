"""Regression tests for the daily planner's county-silence check.

Bug: ``_county_ingest_gaps`` selected ``MAX(created_at)`` from ``blotters``,
a column the table does not have, and swallowed the resulting exception with
``except Exception: return []``. The daily planner therefore always printed
"No counties silent >7 days. ✓" and never produced outreach targets.

These tests build synthetic databases with the production ``blotters`` schema
(``upload_date``, no ``created_at``) and assert that stale counties surface,
fresh ones do not, and the planner writes the outreach section only when a
real gap exists.
"""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from services.agents import daily_planner


SCHEMA = """
CREATE TABLE blotters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT,
    county TEXT,
    upload_date TIMESTAMP,
    incident_count INTEGER,
    status TEXT,
    file_path TEXT,
    notes TEXT,
    source_type TEXT,
    source_document_id INTEGER
);
CREATE TABLE jail_booking_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    county_slug TEXT UNIQUE NOT NULL,
    county_name TEXT NOT NULL,
    facility_name TEXT NOT NULL DEFAULT '',
    roster_url TEXT,
    phone TEXT,
    source_type TEXT NOT NULL DEFAULT 'official_roster',
    coverage_tier TEXT NOT NULL DEFAULT 'standard',
    is_enabled INTEGER NOT NULL DEFAULT 1,
    is_featured INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    last_success_at TEXT,
    latest_error TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE jail_bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER,
    county_slug TEXT NOT NULL,
    county_name TEXT NOT NULL,
    facility_name TEXT NOT NULL,
    person_name TEXT NOT NULL,
    age INTEGER,
    booking_number TEXT,
    booking_at TEXT,
    release_at TEXT,
    charges_summary TEXT DEFAULT '',
    source_url TEXT,
    source_record_id TEXT,
    hash_id TEXT,
    raw_json TEXT,
    name_slug TEXT,
    booking_status TEXT NOT NULL DEFAULT 'current',
    is_current INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT DEFAULT (datetime('now')),
    last_seen_at TEXT DEFAULT (datetime('now')),
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
"""


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def _hours_ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def _make_db(
    path: Path,
    *,
    blotters=(),
    sources=(),
    bookings=(),
) -> Path:
    """Build a synthetic DB.

    ``blotters`` rows are (county, upload_date).
    ``sources`` rows are (county_slug, county_name, is_enabled, last_success_at, latest_error).
    ``bookings`` rows are (county_slug, last_seen_at).
    """
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO blotters (county, upload_date, status) VALUES (?, ?, 'processed')",
            blotters,
        )
        conn.executemany(
            "INSERT INTO jail_booking_sources "
            "(county_slug, county_name, is_enabled, last_success_at, latest_error) "
            "VALUES (?, ?, ?, ?, ?)",
            sources,
        )
        conn.executemany(
            "INSERT INTO jail_bookings (county_slug, county_name, facility_name, "
            "person_name, last_seen_at) VALUES (?, ?, 'Test Jail', 'TEST PERSON', ?)",
            bookings,
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _by_county(gaps: list[dict]) -> dict[str, dict]:
    return {g["county"].lower(): g for g in gaps}


def test_gaps_use_upload_date_and_report_eight_day_county(tmp_path):
    """An 8-day-old blotter is a real gap; a 6-day-old one is not.

    The table deliberately has no created_at column, so the old query would
    fail and the old bare except returned [].
    """
    db = _make_db(
        tmp_path / "blotters.db",
        blotters=[
            ("Silver Bow", _days_ago(8)),
            ("Jefferson", _days_ago(6)),
            (None, _days_ago(1)),  # NULL county must not crash or appear
        ],
    )
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    assert gaps, "expected at least one gap, got [] (the vacuous-check bug)"
    by_county = _by_county(gaps)
    silver = by_county["silver bow"]
    assert 167 <= silver["hours"] <= 200
    assert silver["source"] == "blotter"
    assert silver["last_at"] is not None

    jefferson = by_county["jefferson"]
    assert 143 <= jefferson["hours"] <= 167

    long_silent = [g for g in gaps if g["hours"] >= 7 * 24]
    assert [g["county"] for g in long_silent] == ["Silver Bow"]
    assert len(by_county) == 2


def test_works_with_blotters_only_database(tmp_path):
    """Minimal DBs with no jail tables must still assess blotter freshness."""
    db = _make_db(tmp_path / "blotters_only.db", blotters=[("Silver Bow", _days_ago(9))])
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    assert len(gaps) == 1
    assert gaps[0]["county"] == "Silver Bow"
    assert gaps[0]["hours"] >= 215


def test_roster_freshness_can_clear_an_old_blotter_and_failing_roster_cannot_mask_fresh_blotter(tmp_path):
    """The metric is the newest successful ingest across both feeds."""
    db = _make_db(
        tmp_path / "mixed.db",
        blotters=[
            # Carbon's roster feed is down, but its incident blotter is fresh.
            ("Carbon", _hours_ago(1)),
            # Jefferson's roster is fresh, but its blotter is stale.
            ("Jefferson", _days_ago(30)),
            # Sanders has no blotter and a roster that has been down 8 days.
            ("Sanders", _days_ago(30)),
        ],
        sources=[
            ("carbon", "Carbon", 1, None, "Zuercher API endpoint not found"),
            ("jefferson", "Jefferson", 1, _hours_ago(2), ""),
            ("sanders", "Sanders", 1, _days_ago(8), "temporarily unavailable"),
        ],
    )
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    by_county = _by_county(gaps)
    # Carbon: fresh blotter beats the dead roster -> not silent.
    assert "carbon" not in by_county or by_county["carbon"]["hours"] < 7 * 24
    # Jefferson: fresh roster beats the stale blotter -> not silent.
    assert "jefferson" not in by_county or by_county["jefferson"]["hours"] < 7 * 24
    # Sanders: both feeds are stale -> gap.
    assert "sanders" in by_county
    assert by_county["sanders"]["hours"] >= 7 * 24


def test_enabled_source_that_never_succeeded_is_an_explicit_gap(tmp_path):
    """An enabled adapter with no success is reported with a reason, not hidden."""
    db = _make_db(
        tmp_path / "never.db",
        sources=[
            (
                "sanders",
                "Sanders",
                1,
                None,
                "Sanders roster temporarily unavailable: 404 Client Error",
            ),
        ],
    )
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    assert len(gaps) == 1
    gap = gaps[0]
    assert gap["county"] == "Sanders"
    assert gap["hours"] == 9999.0
    assert gap["reason"] and "never succeeded" in gap["reason"]


def test_policy_blocked_source_is_flagged_but_not_a_new_gap(tmp_path):
    """A publisher-disabled source is visible, but labelled policy-blocked."""
    db = _make_db(
        tmp_path / "policy.db",
        sources=[
            (
                "big-horn",
                "Big Horn",
                1,
                None,
                "Big Horn County CitizenRIMS has public inmate access disabled",
            ),
        ],
    )
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    assert len(gaps) == 1
    gap = gaps[0]
    assert gap["county"] == "Big Horn"
    assert gap["hours"] == 9999.0
    assert gap["policy_blocked"] is True
    assert gap["reason"].startswith("policy-blocked:")


def test_works_with_minimal_source_columns(tmp_path):
    """A registry without latest_error/county_name still assesses freshness."""
    db = tmp_path / "minimal.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE blotters (id INTEGER PRIMARY KEY, county TEXT, upload_date TIMESTAMP);
        CREATE TABLE jail_booking_sources (
            id INTEGER PRIMARY KEY, county_slug TEXT, is_enabled INTEGER,
            last_success_at TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO blotters (county, upload_date) VALUES ('Silver Bow', ?)",
        (_days_ago(9),),
    )
    conn.execute(
        "INSERT INTO jail_booking_sources (county_slug, is_enabled, last_success_at) "
        "VALUES ('big-horn', 1, NULL)"
    )
    conn.commit()
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    by_county = _by_county(gaps)
    assert by_county["silver bow"]["hours"] >= 215
    assert by_county["big horn"]["hours"] == 9999.0
    assert by_county["big horn"]["policy_blocked"] is True
    assert "policy-blocked" in by_county["big horn"]["reason"]


def test_empty_database_returns_an_explicit_schema_gap_not_empty(tmp_path):
    """No readable ingest data must not look like 'all counties healthy'."""
    db = _make_db(tmp_path / "empty.db")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    assert len(gaps) == 1
    assert gaps[0]["county"] == "(schema)"
    assert "no ingest data available" in gaps[0]["reason"]


def test_county_name_and_slug_are_the_same_county(tmp_path):
    """'Silver Bow' (blotters) and 'silver-bow' (registry) must merge."""
    db = _make_db(
        tmp_path / "merge.db",
        blotters=[("Silver Bow", _days_ago(30))],
        sources=[("silver-bow", "Silver Bow", 1, _hours_ago(1), "")],
    )
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    assert len(gaps) == 1
    assert gaps[0]["county"] == "Silver Bow"
    assert gaps[0]["hours"] < 24  # fresh roster, not the 30-day blotter


def test_ingest_report_flags_critical_gap_and_drops_ok_line(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "ingest_gap.db", blotters=[("Silver Bow", _days_ago(8))])
    queue = tmp_path / "queue"
    monkeypatch.setattr(daily_planner, "QUEUE_ROOT", queue)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        daily_planner._generate_ingest_tasks(conn)
    finally:
        conn.close()

    text = next((queue / "ingest").glob("*-daily-pipeline-health.md")).read_text()
    assert "CRITICAL (>120h gap) — 1 counties" in text
    assert "Silver Bow" in text
    assert "All counties within 72h window. ✓" not in text


def test_ingest_report_prints_ok_line_when_everything_is_fresh(tmp_path, monkeypatch):
    db = _make_db(
        tmp_path / "ingest_fresh.db",
        blotters=[("Silver Bow", _days_ago(1))],
        sources=[("jefferson", "Jefferson", 1, _hours_ago(1), "")],
    )
    queue = tmp_path / "queue"
    monkeypatch.setattr(daily_planner, "QUEUE_ROOT", queue)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        daily_planner._generate_ingest_tasks(conn)
    finally:
        conn.close()

    text = next((queue / "ingest").glob("*-daily-pipeline-health.md")).read_text()
    assert "All counties within 72h window. ✓" in text
    assert "CRITICAL (>120h gap" not in text


def test_civic_planner_writes_targets_when_a_gap_exists(tmp_path, monkeypatch):
    db = _make_db(
        tmp_path / "gap.db",
        blotters=[("Silver Bow", _days_ago(8))],
        sources=[("jefferson", "Jefferson", 1, _hours_ago(1), "")],
    )
    queue = tmp_path / "queue"
    monkeypatch.setattr(daily_planner, "QUEUE_ROOT", queue)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        daily_planner._generate_civic_tasks(conn)
    finally:
        conn.close()

    written = next((queue / "civic").glob("*-daily-civic-work.md"))
    text = written.read_text()
    assert "## County outreach targets" in text
    assert "No counties silent >7 days. ✓" not in text
    assert "Silver Bow" in text
    assert "192h since last ingest" in text


def test_civic_planner_prints_check_when_everything_is_fresh(tmp_path, monkeypatch):
    db = _make_db(
        tmp_path / "fresh.db",
        blotters=[("Silver Bow", _days_ago(6))],
        sources=[("jefferson", "Jefferson", 1, _hours_ago(1), "")],
    )
    queue = tmp_path / "queue"
    monkeypatch.setattr(daily_planner, "QUEUE_ROOT", queue)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        daily_planner._generate_civic_tasks(conn)
    finally:
        conn.close()

    written = next((queue / "civic").glob("*-daily-civic-work.md"))
    text = written.read_text()
    assert "No counties silent >7 days. ✓" in text
    assert "## County outreach targets" not in text

def test_ingest_report_separates_policy_blocked_from_real_gaps(tmp_path, monkeypatch):
    """Policy-blocked Big Horn is documented; Sanders still raises as critical."""
    db = _make_db(
        tmp_path / "policy_mixed.db",
        blotters=[("Sanders", _days_ago(8))],
        sources=[
            ("big-horn", "Big Horn", 1, None, "Big Horn County CitizenRIMS ..."),
            ("sanders", "Sanders", 1, None, "Sanders roster temporarily unavailable"),
            ("jefferson", "Jefferson", 1, _hours_ago(1), ""),
        ],
    )
    queue = tmp_path / "queue"
    monkeypatch.setattr(daily_planner, "QUEUE_ROOT", queue)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        daily_planner._generate_ingest_tasks(conn)
    finally:
        conn.close()

    text = next((queue / "ingest").glob("*-daily-pipeline-health.md")).read_text()
    assert "Known policy-blocked sources" in text
    assert "Big Horn" in text
    assert "CRITICAL (>120h gap) — 1 counties" in text
    assert "Sanders" in text


def test_civic_planner_excludes_policy_blocked_from_outreach(tmp_path, monkeypatch):
    """A policy-blocked county is documented, never an outreach target."""
    db = _make_db(
        tmp_path / "policy_civic.db",
        sources=[
            ("big-horn", "Big Horn", 1, None, "Big Horn County CitizenRIMS ..."),
            ("jefferson", "Jefferson", 1, _hours_ago(1), ""),
        ],
    )
    queue = tmp_path / "queue"
    monkeypatch.setattr(daily_planner, "QUEUE_ROOT", queue)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        daily_planner._generate_civic_tasks(conn)
    finally:
        conn.close()

    text = next((queue / "civic").glob("*-daily-civic-work.md")).read_text()
    assert "County outreach targets" not in text
    assert "No active counties silent >7 days. ✓" in text
    assert "Known policy-blocked sources" in text
    assert "Big Horn" in text


def test_policy_blocked_source_with_a_success_is_not_flagged(tmp_path):
    """If the agency later publishes a roster, the block label must clear."""
    db = _make_db(
        tmp_path / "policy_recovered.db",
        sources=[("big-horn", "Big Horn", 1, _hours_ago(2), "")],
        blotters=[("Big Horn", _days_ago(30))],
    )
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        gaps = daily_planner._county_ingest_gaps(conn)
    finally:
        conn.close()

    gap = _by_county(gaps)["big horn"]
    assert gap["policy_blocked"] is False
    assert gap["hours"] < 24  # the fresh roster beats the 30-day blotter
