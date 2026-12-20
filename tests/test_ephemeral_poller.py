"""Tests for the ephemeral PDF ledger and label-date handling."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone

from services.ingestion.ephemeral_poller import (
    Candidate,
    SourceSpec,
    _fallback_label_date,
    _filename_for,
    _upsert_artifact,
    ensure_ledger,
)


def _conn(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def test_upsert_preserves_first_seen_and_updates_last_seen(tmp_path):
    conn = _conn(tmp_path / "ledger.db")
    ensure_ledger(conn)
    spec = SourceSpec(
        key="test-source",
        name="Test source",
        strategy="wordpress_media",
        extractor="roosevelt_roster",
    )
    candidate = Candidate(url="https://example.test/a.pdf", label="a.pdf")
    common = dict(
        digest="a" * 64,
        headers={"ETag": 'W/"1"'},
        path="/tmp/a.pdf",
        size=123,
        pdf_pages=2,
        record_count=2,
        extraction_method="test",
    )

    _upsert_artifact(conn, spec, candidate, status="synced", **common)
    first_row = conn.execute(
        "SELECT first_seen_at, last_seen_at, status FROM ephemeral_artifacts"
    ).fetchone()
    first_seen = first_row["first_seen_at"]

    time.sleep(1.1)
    _upsert_artifact(conn, spec, candidate, status="archived", **common)
    row = conn.execute(
        "SELECT first_seen_at, last_seen_at, status FROM ephemeral_artifacts"
    ).fetchone()

    assert row["first_seen_at"] == first_seen
    assert row["last_seen_at"] > first_seen
    assert row["status"] == "archived"
    conn.close()


def test_filename_for_adds_pdf_and_sanitizes():
    spec = SourceSpec(
        key="whitefish-blotter",
        name="Whitefish",
        strategy="document_center",
        extractor="whitefish_blotter",
    )
    candidate = Candidate(
        url="https://cityofwhitefish.gov/DocumentCenter/View/7255/12-10-log",
        label="12-10-LOG",
    )
    assert _filename_for(spec, candidate) == "whitefish-blotter__12-10-log.pdf"


def test_fallback_label_date_parses_mm_dd_labels():
    parsed = _fallback_label_date("12-7-LOG")
    assert parsed is not None
    assert (parsed.month, parsed.day) == (12, 7)
    current_year = datetime.now(timezone.utc).year
    assert parsed.year in {current_year, current_year - 1}