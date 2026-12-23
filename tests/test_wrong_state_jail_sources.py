"""Guard against same-name counties in other states entering the Montana jail feed.

Regression coverage for the 2026-12 wrong-state ingestion: Garfield (CO),
Carter (OK), Prairie (AR) and Phillips (KS) domains were registered under
Montana slugs and thousands of out-of-state people were published as Montana
bookings. The blocklist must refuse the slug/domain pair, and the public county
directory must not advertise those domains as online rosters.
"""

from __future__ import annotations

import sqlite3

import pytest

import app as app_module
from services.ingestion.jail_bookings import (
    GENERIC_MT_COUNTIES,
    WRONG_STATE_SOURCES,
    _disable_wrong_state_sources,
    _wrong_state_reason,
)

WRONG_STATE_CASES = [
    ("garfield", "https://www.garcosheriff.com/PDFs/current_inmates.pdf"),
    ("carter", "https://cartercountysheriff.us/inmate-search"),
    ("prairie", "https://www.myr2m.com/PrairieCoRoster/NewInmates.aspx"),
    ("phillips", "http://phillipscosheriff.com/inmates/"),
]


def test_wrong_state_blocklist_covers_all_four_domains():
    assert set(WRONG_STATE_SOURCES) == {slug for slug, _ in WRONG_STATE_CASES}
    for slug, url in WRONG_STATE_CASES:
        assert WRONG_STATE_SOURCES[slug]["domain"] in url


@pytest.mark.parametrize("slug,url", WRONG_STATE_CASES)
def test_wrong_state_source_is_refused(slug, url):
    reason = _wrong_state_reason({"county_slug": slug, "roster_url": url})
    assert reason is not None
    assert slug in reason


@pytest.mark.parametrize(
    "slug,url",
    [
        ("yellowstone", "https://www.yellowstonecountymt.gov/sheriff/detention/dcsearch.asp"),
        ("missoula", "https://webapps.missoulacounty.us/jailroster/Inmates"),
        ("flathead", "https://apps.flathead.mt.gov/jailroster/"),
    ],
)
def test_real_montana_sources_are_not_blocked(slug, url):
    assert _wrong_state_reason({"county_slug": slug, "roster_url": url}) is None


def test_blocked_slug_is_refused_even_if_repointed():
    # A future registry edit must not be able to smuggle a blocked county back
    # in by changing the URL; the slug itself is the identity.
    reason = _wrong_state_reason(
        {"county_slug": "garfield", "roster_url": "https://garfieldcountymt.gov/sheriff"}
    )
    assert reason is not None
    assert "garfield" in reason


def test_wrong_state_sources_are_not_in_generic_adapter_set():
    for slug in WRONG_STATE_SOURCES:
        assert slug not in GENERIC_MT_COUNTIES


def test_public_county_directory_does_not_advertise_wrong_state_domains():
    for slug in WRONG_STATE_SOURCES:
        entry = app_module.COUNTY_DIRECTORY[slug]
        assert entry["has_online_roster"] is False
        assert not entry.get("roster_url")


def test_disable_helper_disables_only_wrong_state_rows(tmp_path):
    db = tmp_path / "ingestion.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE jail_booking_sources (
            county_slug TEXT PRIMARY KEY,
            roster_url TEXT,
            is_enabled INTEGER,
            latest_error TEXT,
            updated_at TEXT
        )"""
    )
    conn.executemany(
        "INSERT INTO jail_booking_sources (county_slug, roster_url, is_enabled) VALUES (?, ?, 1)",
        [
            ("garfield", "https://www.garcosheriff.com/PDFs/current_inmates.pdf"),
            ("carter", "https://cartercountysheriff.us/inmate-search"),
            ("prairie", "https://www.myr2m.com/PrairieCoRoster/NewInmates.aspx"),
            ("phillips", "http://phillipscosheriff.com/inmates/"),
            ("yellowstone", "https://www.yellowstonecountymt.gov/sheriff/detention/dcsearch.asp"),
        ],
    )
    disabled = _disable_wrong_state_sources(conn)
    assert set(disabled) == {"garfield", "carter", "prairie", "phillips"}

    rows = dict(
        conn.execute("SELECT county_slug, is_enabled FROM jail_booking_sources").fetchall()
    )
    assert rows["yellowstone"] == 1
    for slug in WRONG_STATE_SOURCES:
        assert rows[slug] == 0
        error = conn.execute(
            "SELECT latest_error FROM jail_booking_sources WHERE county_slug = ?", (slug,)
        ).fetchone()[0]
        assert "wrong-state" in error.lower() or "COLORADO" in error or "OKLAHOMA" in error or "ARKANSAS" in error or "KANSAS" in error
    conn.close()
