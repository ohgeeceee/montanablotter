"""Tests for the deterministic digest aggregator.

These build a throwaway AGENT_QUEUE in tmp_path and assert the aggregate
shapes the spec asks for: missing sections are loud, action items come from
the structured queue, and weekly digests carry the review sections.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "agent-queue" / "bin"
sys.path.insert(0, str(BIN))

DAY = "2026-12-29"
WEEK = "2026-W52"


@pytest.fixture
def agg(tmp_path, monkeypatch):
    queue = tmp_path / "agent-queue"
    for profile in ("ops", "ingest", "dev", "civic"):
        (queue / "digests" / "raw" / profile).mkdir(parents=True)
    monkeypatch.setenv("AGENT_QUEUE", str(queue))
    sys.modules.pop("aggregator", None)
    module = importlib.import_module("aggregator")
    importlib.reload(module)
    return module, queue


def write_raw(queue: Path, profile: str, key: str, status: str, body: str) -> None:
    path = queue / "digests" / "raw" / profile / f"{key}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nprofile: blotter-{profile}\ndate: {key}\n"
        f"generated_at: {key}T06:50:00-07:00\nstatus: {status}\n---\n\n{body}",
        encoding="utf-8",
    )


def write_item(
    queue: Path,
    sub: str,
    name: str,
    *,
    tier: str = "yellow",
    status: str = "open",
    created: str = "2026-12-29T10:00:00Z",
    title: str = "Test item",
) -> None:
    directory = queue / sub / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "ITEM.md").write_text(
        f"---\nprofile: {sub}\ncreated: {created}\ntier: {tier}\n"
        f"status: {status}\n---\n\n# {title}\n",
        encoding="utf-8",
    )


def write_daily(queue: Path, day: str, *, open_count: int, yellow: int,
                ops_status: str = "GREEN") -> None:
    path = queue / "digests" / "daily" / f"{day}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# Montana Blotter — Daily Digest — {day}\n\n"
        f"**Overall: GREEN** • Open queue items: {open_count}"
        f" • Yellow actions (24h): {yellow} • Red-tier proposals open: 0"
        f"\n\n## ops — {ops_status}\n\nplaceholder\n",
        encoding="utf-8",
    )


def test_missing_section_is_loud(agg):
    module, queue = agg
    write_raw(queue, "ops", DAY, "yellow", "## Health\n- site 200\n")
    write_raw(queue, "ingest", DAY, "green", "## Pipeline health\n- ok\n")
    write_raw(queue, "civic", DAY, "green", "## Outreach\n- none\n")
    # dev intentionally absent

    out = module.build_daily(DAY).read_text(encoding="utf-8")

    assert "Missing raw sections: dev" in out
    assert "## dev — MISSING" in out
    assert "dev section missing" in out
    assert "Overall: YELLOW" in out  # missing is not green


def test_ops_duplicate_overall_is_dropped(agg):
    module, queue = agg
    write_raw(
        queue,
        "ops",
        DAY,
        "yellow",
        "# Fleet Supervisor — 2026-12-29\n\n"
        "**Overall: YELLOW** • 1 finding(s) • 0 new queue item(s)\n\n"
        "## Health\n- site 200\n",
    )
    write_raw(queue, "ingest", DAY, "green", "## Pipeline health\n- ok\n")
    write_raw(queue, "dev", DAY, "green", "## Health\n- ok\n")
    write_raw(queue, "civic", DAY, "green", "## Outreach\n- none\n")

    out = module.build_daily(DAY).read_text(encoding="utf-8")

    assert "## ops — YELLOW" in out
    assert "Fleet Supervisor" not in out
    assert "**Overall: YELLOW** • 1 finding(s)" not in out
    assert "## Health" in out


def test_action_items_use_queue_and_ignore_recent_yellow(agg):
    module, queue = agg
    write_raw(queue, "ops", DAY, "yellow", "## Health\n- ok\n")
    write_raw(queue, "ingest", DAY, "green", "## Pipeline health\n- ok\n")
    write_raw(queue, "dev", DAY, "green", "## Health\n- ok\n")
    write_raw(queue, "civic", DAY, "green", "## Outreach\n- none\n")
    write_item(
        queue, "red-tier", "20261229-1155-social-promotion-flag",
        tier="red", title="Social-promotion flag",
    )
    write_item(
        queue, "dev", "20261229-county-adapter-verification",
        tier="red", title="County adapter verification",
    )
    write_item(
        queue, "ops", "20261229-jail-roster-stale-counties",
        tier="yellow", title="Jail rosters stale",
    )
    write_item(
        queue, "ingest", "20261227-old-item",
        tier="yellow", title="Old yellow", created="2026-12-27T10:00:00Z",
    )

    out = module.build_daily(DAY).read_text(encoding="utf-8")

    assert "Review red-tier proposal `agent-queue/red-tier/" in out
    assert "requires your explicit approval" in out
    assert "Review `agent-queue/ops/20261229-jail-roster-stale-counties/`" in out
    # 2-day-old yellow is not re-listed, but is summarized
    assert "20261227-old-item" not in out
    assert "1 other yellow item(s) aged 1–7d" in out


def test_yellow_action_count(agg):
    module, queue = agg
    write_raw(
        queue, "ops", DAY, "yellow",
        "## Yellow-tier actions (last 24h)\n"
        "- one thing to review\n- another thing\n",
    )
    write_raw(queue, "ingest", DAY, "green", "## Pipeline health\n- ok\n")
    write_raw(queue, "dev", DAY, "green", "## Health\n- ok\n")
    write_raw(queue, "civic", DAY, "green", "## Outreach\n- none\n")

    out = module.build_daily(DAY).read_text(encoding="utf-8")
    assert "Yellow actions (24h): 2" in out


def test_yellow_none_counts_zero(agg):
    module, queue = agg
    write_raw(
        queue, "ops", DAY, "green",
        "## Yellow-tier actions (last 24h)\n- (none taken)\n",
    )
    write_raw(queue, "ingest", DAY, "green", "## Pipeline health\n- ok\n")
    write_raw(queue, "dev", DAY, "green", "## Health\n- ok\n")
    write_raw(queue, "civic", DAY, "green", "## Outreach\n- none\n")

    out = module.build_daily(DAY).read_text(encoding="utf-8")
    assert "Yellow actions (24h): 0" in out


def test_seven_day_trend_uses_prior_digests(agg):
    module, queue = agg
    for profile in ("ops", "ingest", "dev", "civic"):
        write_raw(queue, profile, DAY, "green", f"## {profile}\n- ok\n")
    write_daily(queue, "2026-12-28", open_count=4, yellow=2, ops_status="YELLOW")
    write_daily(queue, "2026-12-27", open_count=7, yellow=3, ops_status="RED")

    out = module.build_daily(DAY).read_text(encoding="utf-8")

    assert "→ 7 → 4 → 0" in out
    assert "→ 3 → 2 → 0" in out
    assert "RED → YELLOW → GREEN" in out


def test_weekly_has_review_sections_and_raw(agg):
    module, queue = agg
    write_raw(queue, "ops", WEEK, "green", "## Health\n- weekly ok\n")
    write_raw(queue, "ingest", WEEK, "yellow", "## Pipeline health\n- ok\n")
    write_raw(queue, "dev", WEEK, "green", "## Health\n- ok\n")
    write_raw(queue, "civic", WEEK, "green", "## Outreach\n- none\n")
    write_item(
        queue, "dev", "20261221-red-proposal", tier="red",
        created="2026-12-21T10:00:00Z", title="Red proposal",
    )
    write_item(
        queue, "civic", "20261222-outreach", tier="yellow",
        created="2026-12-22T10:00:00Z", title="Outreach draft",
    )
    (queue / "civic" / "20261222-outreach-test.md").write_text(
        "---\nprofile: civic\ncreated: 2026-12-22T10:00:00Z\n"
        "tier: yellow\nstatus: draft\n---\n\n"
        "# Outreach Draft — Test County\n\n"
        "**Recipient:** fcso@example.gov\n",
        encoding="utf-8",
    )
    (queue / "civic" / "_roster.yaml").write_text(
        "last_reviewed: '2026-12-29'\n"
        "counties:\n"
        "  Beaverhead:\n"
        "    status: active\n"
        "    contacts:\n"
        "      - name: Test\n"
        "        last_contact_at: '2026-12-29 10:00:00'\n"
        "    sources:\n"
        "      - type: jail_roster\n"
        "        last_success_at: '2026-12-29 09:00:00'\n"
        "  Silver Bow:\n"
        "    status: active\n"
        "    contacts: []\n"
        "    sources:\n"
        "      - type: jail_roster\n"
        "        last_success_at: null\n",
        encoding="utf-8",
    )

    out = module.build_weekly(WEEK).read_text(encoding="utf-8")

    assert f"Week {WEEK}" in out
    assert "## Dev queue review" in out
    assert "## Civic queue review" in out
    assert "## County roster snapshot" in out
    assert "## Promotion candidates" in out
    assert "## Action items for Jon" in out
    assert "weekly ok" in out  # ops weekly raw section included
    assert "Red proposal" in out
    assert "fcso@example.gov — Outreach Draft — Test County" in out
    assert "Cooperating, on schedule: 1" in out
    assert "Silent / unknown" in out
    assert "New outreach targets (no contacts on file): 1" in out
    # every profile got a section
    for profile in ("ops", "ingest", "dev", "civic"):
        assert f"### {profile} —" in out


def test_weekly_without_raw_rolls_up(agg):
    module, queue = agg
    # no weekly raw sections at all; daily digests provide the rollup
    for day in ("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24",
                "2026-12-25", "2026-12-26", "2026-12-27"):
        write_daily(queue, day, open_count=1, yellow=0, ops_status="GREEN")

    out = module.build_weekly(WEEK).read_text(encoding="utf-8")

    assert "No weekly raw section" in out
    assert "rollup from the daily digests so far this week" in out
    assert "### ops — GREEN" in out


def test_no_action_items(agg):
    module, queue = agg
    for profile in ("ops", "ingest", "dev", "civic"):
        write_raw(queue, profile, DAY, "green", f"## {profile}\n- ok\n")

    out = module.build_daily(DAY).read_text(encoding="utf-8")

    assert "1. (none) — nothing today is waiting on Jon" in out
    assert "Not enough history for a 7-day trend" in out


def test_deterministic(agg):
    module, queue = agg
    for profile in ("ops", "ingest", "dev", "civic"):
        write_raw(queue, profile, DAY, "yellow", f"## {profile}\n- ok\n")
    write_item(queue, "dev", "20261229-item", tier="red", title="Deterministic")

    first = module.build_daily(DAY).read_text(encoding="utf-8")
    second = module.build_daily(DAY).read_text(encoding="utf-8")
    assert first == second