"""Tests for the fleet supervisor agent (services/agents/supervisor.py)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from services.agents.supervisor import (
    Observations,
    build_findings,
    render_ops_section,
    supervise_once,
)

NOW = datetime(2026, 12, 27, 16, 30, tzinfo=timezone.utc)


def _watchdog(*, web="ok", jobs=(), services=()):
    checks = []
    if web is not None:
        checks.append(
            {
                "name": "web",
                "kind": "service",
                "status": web,
                "status_line": (
                    "HTTP/1.1 200 OK"
                    if web == "ok"
                    else "HTTP/1.1 500 Internal Server Error"
                ),
                "details": "",
            }
        )
    for name, status in jobs:
        checks.append(
            {
                "name": name,
                "kind": "job",
                "status": status,
                "log_path": f"/tmp/{name}.log",
                "last_seen_at": None,
                "age_hours": None,
                "first_due_at": None,
                "max_age_hours": 24,
            }
        )
    for name, status in services:
        checks.append(
            {
                "name": name,
                "kind": "service",
                "status": status,
                "details": "active=inactive sub=dead pid=0",
            }
        )
    failing_jobs = [name for name, status in jobs if status != "ok"]
    failing_services = [name for name, status in services if status != "ok"]
    site_bad = web is not None and web != "ok"
    return {
        "status": "error"
        if failing_jobs or failing_services or site_bad
        else "ok",
        "job_count": len(jobs),
        "service_count": 1 + len(services),
        "failing_count": len(failing_jobs) + len(failing_services) + int(site_bad),
        "failing_jobs": failing_jobs,
        "failing_services": failing_services,
        "checks": checks,
    }


def _sources(**overrides):
    base = {
        "source_count": 146,
        "ok": 11,
        "lagging": 3,
        "stale": 23,
        "incomplete": 0,
        "failing": 0,
        "degraded": 0,
        "blocked": 17,
        "never_run": 61,
        "no_data": 6,
        "pending": 10,
        "disabled": 15,
        "open_alerts": 84,
        "initialized": True,
        "problem_sources": [],
    }
    base.update(overrides)
    return base


def _obs(
    *,
    web="ok",
    jobs=(),
    services=(),
    sources=None,
    disk_percent=42,
    tls_days=90,
    open_by=None,
    aged_by=None,
    missing_sections=(),
):
    open_by = dict(
        open_by
        or {
            "ops": 0,
            "ingest": 0,
            "dev": 0,
            "civic": 0,
            "new-counties": 0,
            "red-tier": 0,
        }
    )
    aged_by = dict(aged_by or {key: 0 for key in open_by})
    total_open = sum(open_by.values())
    aged_total = sum(aged_by.values())
    return Observations(
        collected_at=NOW,
        watchdog=_watchdog(web=web, jobs=jobs, services=services),
        sources=_sources(**(sources or {})),
        disk={
            "path": "/",
            "total_gb": 20.0,
            "used_gb": round(20.0 * disk_percent / 100, 1),
            "free_gb": round(20.0 - 20.0 * disk_percent / 100, 1),
            "used_percent": disk_percent,
        },
        tls_days=tls_days,
        queue={
            "open_by": open_by,
            "total_open": total_open,
            "aged_by": aged_by,
            "aged_total": aged_total,
            "red_open": open_by.get("red-tier", 0),
        },
        digest_sections={p: p not in missing_sections for p in ("ingest", "dev", "civic")},
        errors=[],
    )


def _run(tmp_path: Path, obs: Observations, **kwargs):
    kwargs.setdefault("heartbeat", False)
    return supervise_once(obs, queue_root=tmp_path, now=NOW, **kwargs)


def test_site_down_is_red_and_opens_one_item(tmp_path):
    result = _run(tmp_path, _obs(web="error"))

    assert result.status == "red"
    assert any(f.key == "site:http" and f.tier == "red" for f in result.findings)
    items = [p for p in (tmp_path / "ops").iterdir() if p.is_dir()]
    assert len(items) == 1

    item = (items[0] / "ITEM.md").read_text(encoding="utf-8")
    assert item.startswith("---\nprofile: ops\n")
    assert "tier: red" in item
    assert "status: open" in item
    assert "key: site:http" in item
    assert "## Rollback" in item
    assert "## Verification" in item


def test_second_run_deduplicates_open_findings(tmp_path):
    obs = _obs(web="error")
    first = _run(tmp_path, obs)
    second = _run(tmp_path, obs)

    assert len(first.new_items) == 1
    assert second.new_items == []
    assert second.resolved == []
    assert len([p for p in (tmp_path / "ops").iterdir() if p.is_dir()]) == 1
    state = json.loads((tmp_path / ".supervisor-state.json").read_text(encoding="utf-8"))
    assert state["active"] == ["site:http"]


def test_dry_run_writes_nothing(tmp_path):
    result = _run(tmp_path, _obs(web="error"), dry_run=True)

    assert len(result.new_items) == 1
    assert not (tmp_path / "ops").exists()
    assert not (tmp_path / ".supervisor-state.json").exists()


def test_green_run_has_no_findings_or_items(tmp_path):
    result = _run(tmp_path, _obs())

    assert result.status == "green"
    assert result.findings == []
    assert result.new_items == []
    assert not (tmp_path / "ops").exists()


def test_missing_digest_sections_are_a_finding_and_the_digest_flags_them(tmp_path):
    obs = _obs(missing_sections=("ingest", "dev", "civic"))
    result = _run(tmp_path, obs, write_digest=True)

    assert any(f.key == "digest:missing-sections" for f in result.findings)
    assert result.digest_path is not None and result.digest_path.exists()

    raw = (tmp_path / "digests" / "raw" / "ops" / f"{NOW.date().isoformat()}.md").read_text(
        encoding="utf-8"
    )
    assert "Daily digest is missing raw sections" in raw
    assert "ingest, dev, civic" in raw

    daily = result.digest_path.read_text(encoding="utf-8")
    assert "No raw section for" in daily


def test_disk_and_tls_red_thresholds():
    disk_findings = build_findings(_obs(disk_percent=91))
    assert any(f.key == "disk:/" and f.tier == "red" for f in disk_findings)

    tls_findings = build_findings(_obs(tls_days=10))
    assert any(f.key == "tls:certificate" and f.tier == "red" for f in tls_findings)


def test_render_includes_health_and_no_placeholders():
    obs = _obs(web="error")
    text = render_ops_section(obs, build_findings(obs), [], [], now=NOW, queue_root=Path("/tmp/q"))

    assert "## Health" in text
    assert "Public site:" in text
    assert "Overall: RED" in text
    assert "{" not in text
    assert "None new this run." in text


def test_state_is_valid_json_and_records_active_keys(tmp_path):
    _run(tmp_path, _obs(jobs=(("news_writer_agent", "missing"),)))
    state = json.loads((tmp_path / ".supervisor-state.json").read_text(encoding="utf-8"))
    assert state["version"] == 1
    assert "job:news_writer_agent" in state["active"]
    assert "job:news_writer_agent" in state["items"]


def test_stale_job_evidence_includes_log_path_and_mtime():
    obs = _obs()
    obs.watchdog["checks"] = [
        {
            "name": "missoula_public_report",
            "kind": "job",
            "status": "stale",
            "log_path": "/opt/montanablotter/logs/missoula_fetcher.log",
            "last_seen_at": "2026-12-29T07:10:00Z",
            "age_hours": 9.65,
            "max_age_hours": 2,
            "log_mtime": "2026-12-29T16:10:04Z",
            "log_last_finish_at": "2026-12-29T16:10:04Z",
            "log_last_finish_status": "ok",
            "log_last_finish_exit_code": 0,
        }
    ]

    finding = next(f for f in build_findings(obs) if f.key == "job:missoula_public_report")

    assert "/opt/montanablotter/logs/missoula_fetcher.log" in finding.evidence
    assert "log_mtime=2026-12-29T16:10:04Z" in finding.evidence
    assert "last_job_finish=ok@2026-12-29T16:10:04Z" in finding.evidence
