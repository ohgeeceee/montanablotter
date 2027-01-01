"""
Tests for per-source freshness/completeness telemetry and alerts.

These use throwaway tempdir SQLite databases; they never touch production.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import config
import services.alerts.source_health as alerts
import services.ops.source_health as health


NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
SCHEMA = """
CREATE TABLE jail_booking_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    county_slug TEXT UNIQUE NOT NULL,
    county_name TEXT NOT NULL,
    facility_name TEXT NOT NULL,
    roster_url TEXT,
    phone TEXT,
    source_type TEXT,
    coverage_tier TEXT,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    is_featured INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    last_success_at TEXT,
    latest_error TEXT,
    notes TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE jail_bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER,
    county_slug TEXT,
    county_name TEXT,
    facility_name TEXT,
    person_name TEXT,
    age INTEGER,
    booking_number TEXT,
    booking_at TEXT,
    release_at TEXT,
    charges_summary TEXT,
    charges_json TEXT,
    arresting_agency TEXT,
    source_url TEXT,
    source_record_id TEXT,
    booking_status TEXT,
    is_current INTEGER,
    first_seen_at TEXT,
    last_seen_at TEXT,
    notes TEXT,
    created_at TEXT,
    updated_at TEXT,
    hash_id TEXT,
    raw_json TEXT,
    name_slug TEXT,
    date_of_birth TEXT
);
CREATE TABLE jail_booking_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER,
    run_type TEXT,
    status TEXT,
    fetched_count INTEGER,
    new_count INTEGER,
    updated_count INTEGER,
    missing_count INTEGER,
    started_at TEXT,
    completed_at TEXT,
    notes TEXT
);
CREATE TABLE records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    county TEXT,
    date TEXT,
    incident_type TEXT,
    details TEXT,
    charge_category TEXT,
    officer TEXT
);
CREATE TABLE blotters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    upload_date TEXT,
    county TEXT,
    source_type TEXT
);
CREATE TABLE source_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT,
    created_at TEXT
);
CREATE TABLE court_sources (
    id INTEGER PRIMARY KEY,
    slug TEXT,
    name TEXT,
    source_url TEXT,
    status TEXT,
    last_scraped_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    created_at TEXT
);
CREATE TABLE court_cases (
    id INTEGER PRIMARY KEY,
    court_id INTEGER,
    created_at TEXT,
    charges_text TEXT,
    disposition TEXT,
    defendant_name TEXT
);
CREATE TABLE code_violation_sources (
    id INTEGER PRIMARY KEY,
    source_key TEXT,
    display_name TEXT,
    portal_url TEXT,
    is_enabled INTEGER,
    last_checked_at TEXT,
    last_success_at TEXT,
    latest_error TEXT,
    created_at TEXT
);
CREATE TABLE code_violations (
    id INTEGER PRIMARY KEY,
    source_id INTEGER,
    created_at TEXT,
    violation_type TEXT,
    description TEXT
);
CREATE TABLE civil_filing_sources (
    id INTEGER PRIMARY KEY,
    source_key TEXT,
    display_name TEXT,
    county TEXT,
    source_url TEXT,
    is_enabled INTEGER,
    last_success_at TEXT,
    last_error TEXT,
    created_at TEXT
);
CREATE TABLE civil_filings (
    id INTEGER PRIMARY KEY,
    source_id INTEGER,
    created_at TEXT,
    caption TEXT,
    defendant_name TEXT
);
CREATE TABLE license_sanction_sources (
    id INTEGER PRIMARY KEY,
    board_key TEXT,
    board_name TEXT,
    board_url TEXT,
    last_fetched_at TEXT,
    last_status TEXT,
    created_at TEXT
);
CREATE TABLE license_sanctions (
    id INTEGER PRIMARY KEY,
    source_id INTEGER,
    created_at TEXT,
    action_taken TEXT,
    description TEXT
);
CREATE TABLE app_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "blotter.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()
    monkeypatch.setattr(health, "DB_PATH", str(path))
    monkeypatch.setattr(config, "DB_PATH", str(path))
    monkeypatch.setattr(config, "ADMIN_ALERT_EMAILS", ["admin@example.com"])
    monkeypatch.setattr(config, "SMTP_USER", "")
    monkeypatch.setattr(config, "SMTP_PASSWORD", "")
    monkeypatch.setattr(config, "SMTP_SERVER", "")
    return path


def _connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _add_jail_source(conn, *, source_id=1, slug="beaverhead", name="Beaverhead",
                    url="https://example.test/roster", enabled=1,
                    last_success=None, last_checked=None, error=""):
    conn.execute(
        """
        INSERT INTO jail_booking_sources
            (id, county_slug, county_name, facility_name, roster_url, is_enabled,
             last_checked_at, last_success_at, latest_error, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-01-01 00:00:00')
        """,
        (source_id, slug, name.title(), name, url, enabled, last_checked, last_success, error),
    )


def _add_booking(conn, source_id, *, first_seen, charges="MCA 45-5-206", name="Doe, Jane"):
    conn.execute(
        """
        INSERT INTO jail_bookings
            (source_id, county_slug, county_name, facility_name, person_name,
             charges_summary, first_seen_at, last_seen_at)
        VALUES (?, 'beaverhead', 'Beaverhead', 'Beaverhead County Detention Center', ?,
                ?, ?, ?)
        """,
        (source_id, name, charges, first_seen, first_seen),
    )


def _add_run(conn, source_id, *, completed, new_count, status="success", notes=""):
    conn.execute(
        """
        INSERT INTO jail_booking_runs
            (source_id, run_type, status, fetched_count, new_count, updated_count,
             missing_count, started_at, completed_at, notes)
        VALUES (?, 'scheduled', ?, ?, ?, 0, 0, ?, ?, ?)
        """,
        (source_id, status, new_count, new_count, completed, completed, notes),
    )


def _add_snapshot(conn, *, source_key, status, last_new, checked_at, http_status=None,
                  metrics=None, issues=None, rows_total=10, rows_recent=10, family="jail",
                  county="Test", name="Test Source", url=None, enabled=1):
    cur = conn.execute(
        """
        INSERT INTO source_health_snapshots
            (source_key, family, county, name, source_url, enabled, status,
             last_new_record_at, last_fetch_at, created_at, last_error,
             http_status, http_note, rows_total, rows_recent, metrics_json,
             issues_json, checked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, ?, ?, ?)
        """,
        (
            source_key,
            family,
            county,
            name,
            url,
            enabled,
            status,
            last_new,
            checked_at,
            checked_at,
            http_status,
            rows_total,
            rows_recent,
            json.dumps(metrics or {}),
            json.dumps(issues or []),
            checked_at,
        ),
    )
    return cur.lastrowid


def test_is_stub_charges_recognises_publisher_placeholders():
    assert health._is_stub_charges("Charge details available on the official Flathead County inmate page.")
    assert health._is_stub_charges("available on the official Yellowstone County inmate page.")
    assert health._is_stub_charges("See official portal.")
    assert not health._is_stub_charges("VIOLATION OF PROTECTIVE ORDER (MCA 45-5-626)")
    assert not health._is_stub_charges("")


def test_jail_metrics_exclude_stub_charges(db_path):
    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        _add_jail_source(conn, source_id=1)
        now_iso = NOW.strftime("%Y-%m-%d %H:%M:%S")
        for idx in range(3):
            _add_booking(conn, 1, first_seen=now_iso, charges=f"MCA 45-5-{200 + idx}")
        _add_booking(conn, 1, first_seen=now_iso, charges="Charge details available on the official page.")
        conn.commit()
        metrics = health._jail_metrics(conn, 1, NOW)
        assert metrics["charges_known_rate"] == 0.75
        assert metrics["name_known_rate"] == 1.0
        assert metrics["agency_known_rate"] == 1.0
    finally:
        conn.close()


def test_last_new_record_uses_new_count_not_last_seen(db_path):
    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        _add_jail_source(conn, source_id=1, last_checked=(NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
        old = (NOW - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        _add_run(conn, 1, completed=old, new_count=4)
        _add_run(conn, 1, completed=(NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"), new_count=0)
        conn.commit()

        items = health.collect(conn, now=NOW, probe=False)
        source = next(i for i in items if i.source_key == "jail:beaverhead")
        assert source.last_new_record_at == old
        assert source.status == "lagging"  # 48h < 50h < 72h
    finally:
        conn.close()


def test_stale_when_no_new_records_for_two_days(db_path):
    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        _add_jail_source(conn, source_id=1)
        old = (NOW - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        _add_run(conn, 1, completed=old, new_count=2)
        conn.commit()
        items = health.collect(conn, now=NOW, probe=False)
        source = next(i for i in items if i.source_key == "jail:beaverhead")
        assert source.status == "stale"
        assert source.last_new_record_at == old
    finally:
        conn.close()


def test_http_probe_status_codes(db_path, monkeypatch):
    class FakeResponse:
        def __init__(self, status):
            self.status_code = status

        def close(self):
            pass

    def fake_get(url, **kwargs):
        return FakeResponse(503)

    monkeypatch.setattr(health.requests, "get", fake_get)
    assert health._probe_url("https://example.test") == (503, "http_503")

    def forbidden_get(url, **kwargs):
        return FakeResponse(403)

    monkeypatch.setattr(health.requests, "get", forbidden_get)
    assert health._probe_url("https://example.test") == (403, "bot_blocked")


def test_collect_carries_forward_last_http_status(db_path):
    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        _add_jail_source(conn, source_id=1, url="https://example.test/roster")
        recent = NOW.strftime("%Y-%m-%d %H:%M:%S")
        _add_snapshot(
            conn, source_key="jail:beaverhead", status="ok", last_new=recent,
            checked_at=recent, http_status=200, rows_total=5, rows_recent=5,
        )
        conn.commit()
        items = health.collect(conn, now=NOW, probe=False)
        source = next(i for i in items if i.source_key == "jail:beaverhead")
        assert source.http_status == 200
    finally:
        conn.close()


def test_completeness_issue_uses_prior_baseline(db_path):
    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        now = NOW
        previous_ids = []
        for offset, rate in enumerate((1.0, 1.0, 1.0)):
            checked = (now - timedelta(hours=10 - offset)).strftime("%Y-%m-%d %H:%M:%S")
            previous_ids.append(
                _add_snapshot(
                    conn, source_key="jail:yellowstone", status="ok", last_new=checked,
                    checked_at=checked, metrics={"charges_known_rate": rate},
                    rows_total=100, rows_recent=100,
                )
            )
        current_checked = now.strftime("%Y-%m-%d %H:%M:%S")
        current_id = _add_snapshot(
            conn, source_key="jail:yellowstone", status="incomplete",
            last_new=current_checked, checked_at=current_checked,
            metrics={"charges_known_rate": 0.0}, rows_total=100, rows_recent=100,
        )
        item = health.SourceHealth(
            source_key="jail:yellowstone", family="jail", county="Yellowstone",
            name="Yellowstone", rows_total=100, rows_recent=100,
            metrics={"charges_known_rate": 0.0}, snapshot_id=current_id,
            checked_at=current_checked,
        )
        issues = health._completeness_issues(item, health.POLICIES["jail"], now, conn)
        assert any("charges_known_rate" in issue for issue in issues)
        assert any("baseline" in issue for issue in issues)
    finally:
        conn.close()


def test_alerts_open_remind_and_resolve(db_path, monkeypatch):
    sent = []

    def fake_send(recipients, subject, body):
        sent.append((subject, body))
        return True

    monkeypatch.setattr(alerts, "_send_alert_email", fake_send)

    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        stale_at = (NOW - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        _add_snapshot(
            conn, source_key="jail:chouteau", status="stale", last_new=stale_at,
            checked_at=NOW.strftime("%Y-%m-%d %H:%M:%S"), county="Chouteau",
            name="Chouteau County Sheriff's Office Jail", rows_total=14, rows_recent=0,
            metrics={}, issues=[],
        )
        _add_snapshot(
            conn, source_key="jail:flathead", status="ok", last_new=NOW.strftime("%Y-%m-%d %H:%M:%S"),
            checked_at=NOW.strftime("%Y-%m-%d %H:%M:%S"), county="Flathead",
            name="Flathead County Detention Center", rows_total=267, rows_recent=267,
        )
        conn.commit()

        assert alerts.run(refresh=False, dry_run=False) == 0
        assert len(sent) == 1
        assert "Source health" in sent[0][0]
        assert "Chouteau" in sent[0][1]

        row = conn.execute(
            "SELECT * FROM source_health_alerts WHERE source_key = 'jail:chouteau'"
        ).fetchone()
        assert row["state"] == "open"
        assert row["alert_kind"] == "stale"

        # Immediate rerun: no duplicate, no reminder before the repeat interval.
        assert alerts.run(refresh=False, dry_run=False) == 0
        assert len(sent) == 1

        # Forced reminder bypasses the interval.
        assert alerts.run(refresh=False, dry_run=False, force_reminder=True) == 0
        assert len(sent) == 2
        assert "Ongoing" in sent[1][1]

        # Recovery resolves the alert and sends a resolution notice.
        ok_at = (NOW + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        _add_snapshot(
            conn, source_key="jail:chouteau", status="ok", last_new=ok_at,
            checked_at=ok_at, county="Chouteau",
            name="Chouteau County Sheriff's Office Jail", rows_total=15, rows_recent=15,
        )
        conn.commit()
        assert alerts.run(refresh=False, dry_run=False) == 0
        assert len(sent) == 3
        assert "recovered" in sent[2][0].lower()
        assert conn.execute(
            "SELECT state FROM source_health_alerts WHERE source_key = 'jail:chouteau'"
        ).fetchone()["state"] == "resolved"
    finally:
        conn.close()


def test_build_dashboard_parses_metrics_and_counts(db_path):
    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        recent = NOW.strftime("%Y-%m-%d %H:%M:%S")
        _add_snapshot(
            conn, source_key="jail:flathead", status="ok", last_new=recent,
            checked_at=recent, http_status=200,
            metrics={"charges_known_rate": 0.9, "name_known_rate": 1.0},
            rows_total=267, rows_recent=267,
        )
        _add_snapshot(
            conn, source_key="jail:chouteau", status="stale",
            last_new=(NOW - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"),
            checked_at=recent, rows_total=14, rows_recent=0,
        )
        conn.commit()
        dashboard = health.build_dashboard(conn)
        assert dashboard["initialized"] is True
        assert dashboard["summary"]["source_count"] == 2
        assert dashboard["summary"]["ok"] == 1
        assert dashboard["summary"]["stale"] == 1
        chouteau = next(e for e in dashboard["entries"] if e["source_key"] == "jail:chouteau")
        assert chouteau["last_new_age_hours"] is not None
        assert chouteau["metrics"] == {}
    finally:
        conn.close()


def _seed_never_run_civilians(conn, counties):
    checked = NOW.strftime("%Y-%m-%d %H:%M:%S")
    for county in counties:
        _add_snapshot(
            conn,
            source_key=f"civil:icourtcase-{county.lower().replace(' ', '-')}",
            family="civil_filings",
            county=county,
            name=f"{county} County Civil Filing",
            status="never_run",
            last_new=None,
            checked_at=checked,
            rows_total=0,
            rows_recent=0,
        )


def test_alerts_collapse_never_run_backlog_into_coverage_gap(db_path, monkeypatch):
    sent = []

    def fake_send(recipients, subject, body):
        sent.append((subject, body))
        return True

    monkeypatch.setattr(alerts, "_send_alert_email", fake_send)

    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        _seed_never_run_civilians(
            conn,
            ["Beaverhead", "Big Horn", "Blaine", "Broadwater", "Carbon", "Carter"],
        )
        # Simulate the existing backlog: one open per-source alert per county.
        for county in ["Beaverhead", "Big Horn", "Blaine", "Broadwater", "Carbon", "Carter"]:
            conn.execute(
                "INSERT INTO source_health_alerts "
                "(source_key, alert_kind, state, summary, name, county, "
                " first_detected_at, last_detected_at, updated_at) "
                "VALUES (?, 'never_run', 'open', 'never run', 'x', ?, "
                " datetime('now'), datetime('now'), datetime('now'))",
                (f"civil:icourtcase-{county.lower().replace(' ', '-')}", county),
            )
        conn.commit()

        assert alerts.run(refresh=False, dry_run=False) == 0
        assert len(sent) == 1
        assert "coverage gap" in sent[0][1]
        assert "6 sources" in sent[0][1]
        assert "Consolidated 6 per-source" in sent[0][1]

        open_alerts = conn.execute(
            "SELECT source_key, alert_kind FROM source_health_alerts WHERE state = 'open'"
        ).fetchall()
        assert len(open_alerts) == 1
        assert open_alerts[0]["source_key"] == "civil_filings:coverage-gap"
        assert open_alerts[0]["alert_kind"] == "coverage_gap"

        # Per-source history is retained as resolved, not deleted.
        resolved = conn.execute(
            "SELECT COUNT(*) FROM source_health_alerts "
            "WHERE state = 'resolved' AND alert_kind = 'never_run'"
        ).fetchone()[0]
        assert resolved == 6
    finally:
        conn.close()


def test_alerts_keep_individual_never_run_below_gap_threshold(db_path, monkeypatch):
    sent = []

    def fake_send(recipients, subject, body):
        sent.append((subject, body))
        return True

    monkeypatch.setattr(alerts, "_send_alert_email", fake_send)

    conn = _connect(db_path)
    try:
        health.ensure_schema(conn)
        _seed_never_run_civilians(conn, ["Beaverhead", "Big Horn"])
        conn.commit()

        assert alerts.run(refresh=False, dry_run=False) == 0
        kinds = sorted(
            row["alert_kind"]
            for row in conn.execute("SELECT alert_kind FROM source_health_alerts WHERE state = 'open'")
        )
        assert kinds == ["never_run", "never_run"]
        assert not any(
            row["alert_kind"] == "coverage_gap"
            for row in conn.execute("SELECT alert_kind FROM source_health_alerts")
        )
    finally:
        conn.close()