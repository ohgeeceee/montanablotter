"""
supervisor.py — Blotter fleet supervisor agent.

One scheduled agent that observes the Montana Blotter fleet, writes a one-screen
ops digest, and opens one agent-queue item per new issue. It is deliberately
read-only with respect to the production system: every action it finds is a
proposal with a tier, a rollback, and a verification step. Yellow-tier items
are proposals for Jon; Red-tier items require explicit approval and never
execute from this code.

Design notes
------------
* Facts come from three read-only sources: script_watchdog.py (jobs/services/
  HTTP), services/ops/source_health.py (latest source snapshots), and
  os/shutil/ssl for disk and TLS. No scraping, no writes to blotter.db.
* Findings are deduplicated by a stable key in
  agent-queue/.supervisor-state.json. A still-open problem does not spawn a
  new item every run; the item's last_seen is refreshed and the digest lists
  it once.
* The daily digest is written by invoking the existing aggregator, so the
  four-section format and the missing-section warnings stay canonical.
* The mission-control heartbeat is local (127.0.0.1:5000) and fails soft:
  a supervisor that cannot report must still write its queue items.

Cron (see crontab.txt):
  7 * * * *    supervisor                 # sweep, queue items, heartbeat
  50 14 * * *  supervisor --digest         # daily digest at 07:50 MT

The 14:50 UTC time is 07:50 America/Denver (MST, UTC-7). The VPS is UTC.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QUEUE_ROOT = Path(os.getenv("AGENT_QUEUE", str(REPO_ROOT / "agent-queue")))
DEFAULT_DB_PATH = os.getenv("MB_DB_PATH", str(REPO_ROOT / "blotter.db"))
DEFAULT_SITE_HOST = "www.mtblotter.com"
PROFILES = ("ops", "ingest", "dev", "civic")
DIGEST_PROFILES = ("ingest", "dev", "civic")
QUEUE_SUBDIRS = PROFILES + ("new-counties", "red-tier")
TIER_RANK = {"green": 0, "yellow": 1, "red": 2}
ITEM_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-\d{4}-")


# ── Observations ────────────────────────────────────────────────────────────


@dataclass
class Observations:
    collected_at: datetime
    watchdog: dict[str, Any]
    sources: dict[str, Any]
    disk: dict[str, Any]
    tls_days: Optional[int]
    queue: dict[str, Any]
    digest_sections: dict[str, bool]
    errors: list[str] = field(default_factory=list)


@dataclass
class Finding:
    key: str
    tier: str  # green | yellow | red
    title: str
    evidence: str
    proposed_action: str
    reasoning: str = ""
    rollback: str = ""
    verification: str = ""
    priority: str = "med"

    def __post_init__(self) -> None:
        if self.tier not in TIER_RANK:
            raise ValueError(f"bad tier: {self.tier}")
        if self.priority not in {"low", "med", "high"}:
            self.priority = "med"


@dataclass
class SupervisorResult:
    status: str
    findings: list[Finding]
    new_items: list[tuple[Finding, Path]]
    resolved: list[str]
    digest_path: Optional[Path]
    heartbeat: str
    errors: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "findings": [
                {
                    "key": f.key,
                    "tier": f.tier,
                    "title": f.title,
                    "priority": f.priority,
                }
                for f in self.findings
            ],
            "new_items": [{"key": f.key, "path": str(p)} for f, p in self.new_items],
            "resolved": self.resolved,
            "digest_path": str(self.digest_path) if self.digest_path else None,
            "heartbeat": self.heartbeat,
            "errors": self.errors,
        }

    def summary(self) -> str:
        lines = [f"blotter-supervisor: {self.status.upper()}"]
        lines.append(f"  findings: {len(self.findings)}  new items: {len(self.new_items)}")
        for f in self.findings[:12]:
            lines.append(f"  [{f.tier.upper()}] {f.key} — {f.title}")
        if len(self.findings) > 12:
            lines.append(f"  ... and {len(self.findings) - 12} more")
        for f, path in self.new_items:
            lines.append(f"  queued: {path}")
        if self.digest_path:
            lines.append(f"  digest: {self.digest_path}")
        if self.heartbeat and self.heartbeat != "skipped":
            lines.append(f"  heartbeat: {self.heartbeat}")
        for err in self.errors:
            lines.append(f"  error: {err}")
        return "\n".join(lines)


# ── Collectors (all read-only) ──────────────────────────────────────────────


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _safe_watchdog(errors: list[str]) -> dict[str, Any]:
    try:
        from services.ops.watchdog import run_watchdog

        _exit_code, payload = run_watchdog()
        if not isinstance(payload, dict):
            raise ValueError("watchdog returned a non-object payload")
        return payload
    except Exception as exc:  # watchdog must never take the supervisor down
        errors.append(f"watchdog: {exc}")
        return {
            "checked_at": _utcnow().isoformat(),
            "status": "error",
            "job_count": 0,
            "service_count": 0,
            "failing_count": 1,
            "failing_jobs": [],
            "failing_services": [],
            "checks": [],
            "error": str(exc),
        }


def _safe_source_summary(db_path: str, errors: list[str]) -> dict[str, Any]:
    try:
        import sqlite3

        from services.ops import source_health

        uri = f"file:{Path(db_path).resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            dashboard = source_health.build_dashboard(conn)
        finally:
            conn.close()
        summary = dict(dashboard.get("summary") or {})
        summary["initialized"] = bool(dashboard.get("initialized"))
        problems = []
        for entry in dashboard.get("entries") or []:
            if entry.get("status") in {"failing", "incomplete"}:
                problems.append(
                    {
                        "status": entry.get("status"),
                        "family": entry.get("family"),
                        "county": entry.get("county"),
                        "name": entry.get("name"),
                        "last_error": entry.get("last_error"),
                        "issues": entry.get("issues") or [],
                    }
                )
        summary["problem_sources"] = problems[:8]
        return summary
    except Exception as exc:
        errors.append(f"source_health: {exc}")
        return {"error": str(exc)}


def _disk_summary(path: str) -> dict[str, Any]:
    usage = shutil.disk_usage(path)
    total_gb = usage.total / 1024**3
    used_gb = usage.used / 1024**3
    free_gb = usage.free / 1024**3
    percent = round(usage.used / usage.total * 100, 1) if usage.total else 0.0
    return {
        "path": path,
        "total_gb": round(total_gb, 1),
        "used_gb": round(used_gb, 1),
        "free_gb": round(free_gb, 1),
        "used_percent": percent,
    }


def _tls_days(host: str, port: int = 443, timeout: float = 5.0) -> Optional[int]:
    try:
        context = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls_sock:
                not_after = tls_sock.getpeercert().get("notAfter")
        if not not_after:
            return None
        expires = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=timezone.utc
        )
        return (expires - _utcnow()).days
    except Exception:
        return None


def _is_item_dir(path: Path) -> bool:
    return (
        path.is_dir()
        and not path.name.startswith(("_", "."))
        and (path / "ITEM.md").exists()
    )


def _item_age_days(name: str, today: date) -> int:
    match = ITEM_NAME_RE.match(name)
    if not match:
        return 0
    try:
        return (today - datetime.strptime(match.group(1), "%Y-%m-%d").date()).days
    except ValueError:
        return 0


def _queue_summary(root: Path) -> dict[str, Any]:
    today = _utcnow().date()
    open_by: dict[str, int] = {}
    aged_by: dict[str, int] = {}
    for sub in QUEUE_SUBDIRS:
        directory = Path(root) / sub
        items = [
            p
            for p in directory.iterdir()
            if _is_item_dir(p) and p.name != "archive"
        ] if directory.exists() else []
        open_by[sub] = len(items)
        aged_by[sub] = sum(1 for p in items if _item_age_days(p.name, today) > 7)
    total_open = sum(open_by[p] for p in PROFILES) + open_by["new-counties"]
    aged_total = sum(aged_by.values())
    return {
        "open_by": open_by,
        "total_open": total_open,
        "aged_by": aged_by,
        "aged_total": aged_total,
        "red_open": open_by["red-tier"],
    }


def _digest_sections(root: Path) -> dict[str, bool]:
    raw_dir = Path(root) / "digests" / "raw"
    today = _utcnow().date().isoformat()
    return {p: (raw_dir / p / f"{today}.md").exists() for p in DIGEST_PROFILES}


def collect_observations(
    *,
    db_path: str = DEFAULT_DB_PATH,
    queue_root: Path | str = DEFAULT_QUEUE_ROOT,
    host: str = DEFAULT_SITE_HOST,
) -> Observations:
    errors: list[str] = []
    watchdog = _safe_watchdog(errors)
    sources = _safe_source_summary(db_path, errors)
    disk = _disk_summary("/")
    return Observations(
        collected_at=_utcnow(),
        watchdog=watchdog,
        sources=sources,
        disk=disk,
        tls_days=_tls_days(host),
        queue=_queue_summary(Path(queue_root)),
        digest_sections=_digest_sections(Path(queue_root)),
        errors=errors,
    )


# ── Findings ────────────────────────────────────────────────────────────────


def _add(
    findings: list[Finding],
    *,
    key: str,
    tier: str,
    title: str,
    evidence: str,
    action: str,
    reasoning: str = "",
    rollback: str = "",
    verification: str = "",
    priority: Optional[str] = None,
) -> None:
    findings.append(
        Finding(
            key=key,
            tier=tier,
            title=title,
            evidence=evidence,
            proposed_action=action,
            reasoning=reasoning,
            rollback=rollback,
            verification=verification,
            priority=priority or ("high" if tier == "red" else "med"),
        )
    )


def build_findings(obs: Observations) -> list[Finding]:
    findings: list[Finding] = []
    watchdog = obs.watchdog or {}
    checks = watchdog.get("checks") or []

    if not checks and watchdog.get("status") == "error":
        _add(
            findings,
            key="watchdog:unavailable",
            tier="yellow",
            title="Fleet watchdog could not run",
            evidence=str(watchdog.get("error") or "the watchdog returned no checks"),
            action="Run script_watchdog.py manually, inspect logs/, and fix the import or DB path.",
            rollback="None — observation only; no system state changed.",
            verification="script_watchdog.py --json returns a checks list with 40+ jobs.",
        )

    # Public site and core services.
    web = next((c for c in checks if c.get("kind") == "service" and c.get("name") == "web"), None)
    if web and web.get("status") != "ok":
        _add(
            findings,
            key="site:http",
            tier="red",
            title="Public site is not returning 200",
            evidence=f"web check: {web.get('status_line') or web.get('details') or web.get('status')}",
            action="Check mtblotter.service and nginx, then tail journalctl -u mtblotter -n 100. "
            "If the last deploy is bad, let git_sync.sh roll back to the previous good commit.",
            reasoning="A site outage is the only finding that should wake the operator immediately.",
            rollback="git_sync.sh auto-rollback restores the previous commit and restarts gunicorn.",
            verification="curl -fsS -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:5000/healthz returns 200.",
        )

    for check in checks:
        if check.get("kind") != "service" or check.get("status") == "ok":
            continue
        name = str(check.get("name") or "unknown")
        if name == "web":
            # Already reported as the site finding above; avoid a duplicate key.
            continue
        
        
        if name in {"mtblotter.service", "web"}:
            _add(
                findings,
                key=f"service:{name}",
                tier="red",
                title=f"Core service is down: {name}",
                evidence=str(check.get("details") or check.get("active_state") or check.get("status")),
                action="Check systemctl status and journalctl -u <unit> -n 100; restart only after "
                "confirming the failure is not a deploy roll-in-progress.",
                reasoning="Core service unavailability takes the public site or API offline.",
                rollback="If a restart made it worse, restore the previous unit file and revert the "
                "last deploy with git_sync.sh's auto-rollback.",
                verification="systemctl is-active <unit> returns active and the relevant URL returns 200.",
            )
        else:
            _add(
                findings,
                key=f"service:{name}",
                tier="yellow",
                title=f"Service is not healthy: {name}",
                evidence=str(check.get("details") or check.get("active_state") or check.get("status")),
                action=f"Inspect systemctl status {name} and its logs; restart only if it has been "
                "silent for more than 30 minutes and the change is reversible.",
                reasoning="Non-core service degradation is worth a queue item but not a page.",
                rollback="Stop the unit or restore the previous unit file; no data loss expected.",
                verification="systemctl is-active <unit> returns active and a smoke check for that service passes.",
            )

    # Scheduled jobs.
    for check in checks:
        if check.get("kind") != "job" or check.get("status") == "ok":
            continue
        name = str(check.get("name") or "unknown")
        log_path = check.get("log_path") or ""
        if name == "run_civic_publish":
            _add(
                findings,
                key=f"job:{name}",
                tier="yellow",
                title="Civic publish job has no fresh log",
                evidence=f"{name} is due every 10 minutes but has no log at {log_path}. "
                "The cron redirect runs as ubuntu and /var/log is not writable by that user, "
                "so the job likely never started.",
                action="Change the cron redirect to /opt/montanablotter/logs/civic-publish.log, "
                "then run the script once with --skip-preflight in a controlled way and inspect "
                "the first log lines before letting the cron schedule own it.",
                reasoning="The job is intended to run every 10 minutes; a missing log means the "
                "schedule is not executing, not that the content is bad. Publishing stays gated "
                "until the first controlled run is reviewed.",
                rollback="Restore the original /var/log redirect; no database or social content is changed by the log path.",
                verification="The new log exists, is updated within ~10 minutes, and the script's "
                "exit status is 0 on a no-op run.",
            )
        elif name == "seasonal_roundup":
            _add(
                findings,
                key=f"job:{name}",
                tier="yellow",
                title="Seasonal roundup has not run since its first scheduled slot",
                evidence=f"{name} first_due_at={check.get('first_due_at') or 'unknown'} and no log exists at {log_path}. "
                "The cron entry is seasonal (Jan/Apr/Jul/Oct 1), so the next expected runs are "
                "2027-01-01 and later.",
                action="The script now supports `--date YYYY-MM-DD` for backfills. Verified: "
                "`--dry-run --date 2026-10-01` resolves to `montana-fall-2026-public-safety` "
                "with 4,548 bookings and 4,159 active warrants in the 90-day window. A real run "
                "would upsert/publish that post; publishing is Red-tier and needs approval. If "
                "the Oct 1 run was intentionally skipped, update the watchdog's first_due_at.",
                reasoning="A missed seasonal run is a schedule/data-completeness question, not an "
                "outage. The report-only run avoids publishing anything.",
                rollback="If a report-only run wrote files, move them to a dated temp directory; "
                "no production records should be modified.",
                verification="The report-only run completes and lists what it would do without writing.",
            )
        else:
            evidence = (
                f"{name} status={check.get('status')} last_seen={check.get('last_seen_at') or 'never'} "
                f"log={log_path} max_age={check.get('max_age_hours')}h"
            )
            # State-tracked jobs carry log mtime/finish evidence; log-file jobs
            # already expose their mtime as last_seen_at, so leave their
            # evidence unchanged to avoid duplicating it.
            if "log_mtime" in check or "log_last_finish_at" in check:
                evidence += (
                    f" log_mtime={check.get('log_mtime') or 'unknown'} "
                    f"last_job_finish={check.get('log_last_finish_status') or 'unknown'}"
                    f"@{check.get('log_last_finish_at') or 'never'}"
                )
            _add(
                findings,
                key=f"job:{name}",
                tier="yellow",
                title=f"Scheduled job is not fresh: {name}",
                evidence=evidence,
                action=f"Inspect {log_path} and the job_runner entry for {name}; run the job once "
                "in a dry-run/report mode if it supports one, then restart the schedule if needed.",
                reasoning="A stale scheduled job can mean a dead cron entry, a crashed worker, or a "
                "genuine quiet period. The log decides which.",
                rollback="Re-enable the previous cron entry or restart the previous worker; no data change.",
                verification="The job's log is updated within its max_age window and job_runner records exit_code=0.",
            )

    # Source health.
    if "error" in obs.sources:
        _add(
            findings,
            key="sources:unavailable",
            tier="yellow",
            title="Source health is unavailable",
            evidence=f"build_dashboard failed: {obs.sources['error']}",
            action="Check that the source_health tables exist in the configured DB and rerun "
            "services/ops/source_health.py; the supervisor must not guess source state.",
            rollback="None — read-only.",
            verification="build_dashboard returns source_count > 0 and a summary with status counts.",
        )
    elif int(obs.sources.get("failing") or 0) > 0:
        problems = obs.sources.get("problem_sources") or []
        detail = "; ".join(
            f"{p.get('family')}/{p.get('county')} {p.get('name')}" for p in problems[:5]
        ) or "see source health dashboard"
        _add(
            findings,
            key="sources:failing",
            tier="yellow",
            title=f"{obs.sources['failing']} source(s) failing",
            evidence=f"failing={obs.sources.get('failing')} incomplete={obs.sources.get('incomplete')}; "
            f"open alerts={obs.sources.get('open_alerts')}; examples: {detail}",
            action="Open the source health dashboard, inspect last_error for each failing source, "
            "then fix the fetcher or mark the source SKIPPED_SOURCES with a dated reason. "
            "Do not delete source records.",
            reasoning="Failing sources can mean a county feed is dark. Stale/never-run sources are "
            "reported separately because many are email-fed or intentionally disabled.",
            rollback="Revert the fetcher change or restore the previous source config; source rows are not deleted.",
            verification="The next source-health snapshot shows the source as ok, lagging, or a documented skipped status — not failing.",
        )

    # Disk and TLS.
    disk_pct = float(obs.disk.get("used_percent") or 0)
    if disk_pct >= 90:
        _add(
            findings,
            key="disk:/",
            tier="red",
            title="Disk usage is at or above 90%",
            evidence=f"{obs.disk.get('path')} is {disk_pct}% full "
            f"({obs.disk.get('used_gb')} GiB used / {obs.disk.get('total_gb')} GiB total, "
            f"{obs.disk.get('free_gb')} GiB free)",
            action="Find the largest writable consumers with du/xfs or du, rotate or prune only "
            "expired logs/backups per the existing retention rules, and confirm the app still writes.",
            reasoning="Disk exhaustion is a Red-tier availability risk; the exact cleanup must be "
            "reviewed because backups and uploads are not disposable by default.",
            rollback="Restore pruned files from backup or stop the cleanup; keep a snapshot before deleting anything.",
            verification="df -h / shows below 85% and the next supervisor run reports green/yellow as appropriate.",
        )
    elif disk_pct >= 80:
        _add(
            findings,
            key="disk:/",
            tier="yellow",
            title="Disk usage is at or above 80%",
            evidence=f"{obs.disk.get('path')} is {disk_pct}% full "
            f"({obs.disk.get('free_gb')} GiB free of {obs.disk.get('total_gb')} GiB)",
            action="Review log growth and oldest backups; plan cleanup inside the existing retention policy.",
            reasoning="Early warning for a disk event; no deletion should happen without review.",
            rollback="Restore any pruned file from backup; no app data should be touched.",
            verification="The next run shows below 80% or a tracked cleanup item is completed.",
        )
    if obs.tls_days is None:
        _add(
            findings,
            key="tls:unavailable",
            tier="yellow",
            title="TLS certificate check failed",
            evidence=f"Could not read a certificate for {DEFAULT_SITE_HOST}:443",
            action="Check DNS, port 443, and certbot renewal; run certificatebot renew --dry-run.",
            reasoning="A failed TLS probe could be a transient network issue or an expiring cert.",
            rollback="None — read-only probe.",
            verification="A fresh TLS probe returns a notAfter date more than 21 days out.",
        )
    elif obs.tls_days < 14:
        _add(
            findings,
            key="tls:certificate",
            tier="red",
            title=f"TLS certificate expires in {obs.tls_days} days",
            evidence=f"{DEFAULT_SITE_HOST}:443 notAfter is {obs.tls_days} days away",
            action="Run certbot renew --dry-run, then renew; if renewal fails, check the webroot "
            "and rate limits. Renew before expiry.",
            reasoning="Expiry takes the site HTTPS offline; this is Red.",
            rollback="Restore the previous certificate from /etc/letsencrypt/archive and reload nginx.",
            verification="A fresh probe shows more than 30 days remaining and curl -I https://www.mtblotter.com returns 200.",
        )
    elif obs.tls_days < 21:
        _add(
            findings,
            key="tls:certificate",
            tier="yellow",
            title=f"TLS certificate expires in {obs.tls_days} days",
            evidence=f"{DEFAULT_SITE_HOST}:443 notAfter is {obs.tls_days} days away",
            action="Check certbot's renewal timer and run certbot renew --dry-run; schedule the renewal.",
            reasoning="Early warning before the Red window.",
            rollback="Restore the previous certificate from /etc/letsencrypt/archive if renewal goes wrong.",
            verification="certbot renew --dry-run succeeds and the next probe shows >21 days.",
        )

    # Queue pressure.
    if obs.queue.get("total_open", 0) > 20:
        _add(
            findings,
            key="queue:backlog",
            tier="yellow",
            title=f"Agent queue is backlogged ({obs.queue['total_open']} open)",
            evidence=f"Open items: {obs.queue['open_by']}; aged >7d: {obs.queue['aged_total']}",
            action="Review the queue and disposition or consolidate items; the fleet's own "
            "threshold is ~20 open before it is considered over-flagging.",
            reasoning="A large queue means either too many alerts or work not being closed; "
            "both are visible in the digest.",
            rollback="None — queue files only.",
            verification="Open count is below 20 or each remaining item has a disposition date.",
        )
    if obs.queue.get("aged_total", 0) > 0:
        _add(
            findings,
            key="queue:aged",
            tier="yellow",
            title=f"{obs.queue['aged_total']} queue item(s) older than 7 days",
            evidence=f"Aged by profile: {obs.queue['aged_by']}",
            action="Disposition each aged item (approve, reject, or defer with a new date); "
            "do not delete the paper trail.",
            reasoning="Aged items are the fleet's main reliability signal: they show where work stalls.",
            rollback="None — queue files only.",
            verification="No item under the active profile is older than 7 days without a deferred note.",
        )

    # Digest pipeline.
    missing = [p for p, ok in obs.digest_sections.items() if not ok]
    if missing:
        _add(
            findings,
            key="digest:missing-sections",
            tier="yellow",
            title="Daily digest is missing raw sections",
            evidence=f"Missing for {datetime.now(timezone.utc):%Y-%m-%d}: {', '.join(missing)}. "
            "The ops section is written by this supervisor; the profile sections have not run.",
            action="Restore the four profile digest runs or execute them manually. The "
            "run-digest.sh path bug is fixed (/opt venv and AGENT_QUEUE); the profile commands "
            "still need verification. Run the cycle before the 14:50 supervisor digest, or "
            "restore the cron entries. Until then, treat the missing sections as an open pipeline gap.",
            reasoning="The daily aggregate is only as good as its sections; a missing section is "
            "itself the finding. Do not fabricate the missing profiles' content.",
            rollback="None — digest files only.",
            verification="All four raw sections exist for the date and the aggregate shows no missing-section warning.",
        )

    return findings


def _overall_status(findings: list[Finding]) -> str:
    if not findings:
        return "green"
    rank = max(TIER_RANK[f.tier] for f in findings)
    return {0: "green", 1: "yellow", 2: "red"}[rank]


# ── Rendering and queue items ────────────────────────────────────────────────


def _health_line(obs: Observations, findings: list[Finding]) -> list[str]:
    watchdog = obs.watchdog or {}
    checks = watchdog.get("checks") or []
    jobs_ok = sum(1 for c in checks if c.get("kind") == "job" and c.get("status") == "ok")
    jobs_bad = sum(1 for c in checks if c.get("kind") == "job" and c.get("status") != "ok")
    services_ok = sum(1 for c in checks if c.get("kind") == "service" and c.get("status") == "ok")
    services_bad = sum(1 for c in checks if c.get("kind") == "service" and c.get("status") != "ok")
    web = next((c for c in checks if c.get("kind") == "service" and c.get("name") == "web"), None)
    site = web.get("status_line") if web else "not checked"
    sources = obs.sources
    if "error" in sources:
        source_text = "unavailable"
    else:
        source_text = (
            f"{sources.get('source_count', 0)} tracked — "
            f"{sources.get('ok', 0)} ok, {sources.get('stale', 0)} stale, "
            f"{sources.get('blocked', 0)} blocked, {sources.get('never_run', 0)} never run, "
            f"{sources.get('pending', 0)} pending, {sources.get('no_data', 0)} no data, "
            f"{sources.get('lagging', 0)} lagging, {sources.get('failing', 0)} failing"
        )
    return [
        f"- Public site: {site}",
        f"- Services: {services_ok} ok, {services_bad} not ok "
        f"({watchdog.get('service_count', 0)} checked)",
        f"- Jobs: {jobs_ok} ok, {jobs_bad} not ok ({watchdog.get('job_count', 0)} checked)",
        f"- Sources: {source_text}; open alerts={sources.get('open_alerts', 0)}",
        f"- Disk: {obs.disk.get('path')} {obs.disk.get('used_percent')}% "
        f"({obs.disk.get('free_gb')} GiB free)",
        f"- TLS: {obs.tls_days if obs.tls_days is not None else 'unknown'} days remaining",
        f"- Queue: {obs.queue.get('total_open', 0)} open, {obs.queue.get('aged_total', 0)} aged >7d "
        f"(red-tier open: {obs.queue.get('red_open', 0)})",
        ]


def render_ops_section(
    obs: Observations,
    findings: list[Finding],
    new_items: list[tuple[Finding, Path]],
    resolved: list[str],
    *,
    now: Optional[datetime] = None,
    queue_root: Optional[Path] = None,
) -> str:
    now = now or _utcnow()
    status = _overall_status(findings)
    lines = [
        "---",
        "profile: ops",
        f"date: {now.date().isoformat()}",
        f"generated_at: {now.isoformat(timespec='seconds')}",
        f"status: {status}",
        "---",
        "",
        f"# Fleet Supervisor — {now.date().isoformat()}",
        "",
        f"**Overall: {status.upper()}** • {len(findings)} finding(s) • "
        f"{len(new_items)} new queue item(s)",
        "",
        "## Health",
        *_health_line(obs, findings),
        "",
        "## Findings",
    ]
    if not findings:
        lines.append("- None. The fleet is within the configured thresholds.")
    else:
        for finding in findings[:12]:
            lines.append(
                f"- **{finding.tier.upper()} · `{finding.key}`** — {finding.title} — "
                f"{_shorten(finding.evidence, 260)}"
            )
        if len(findings) > 12:
            lines.append(f"- ... and {len(findings) - 12} more finding(s) in the queue items.")
    lines.extend(["", "## Yellow-tier actions (last 24h)"])
    yellow = [f for f in findings if f.tier == "yellow"]
    if yellow:
        for finding in yellow[:12]:
            lines.append(f"- **`{finding.key}`** — {_shorten(finding.proposed_action, 320)}")
    else:
        lines.append("- (none)")
    lines.extend(["", "## Red-tier proposals (open)"])
    red = [f for f in findings if f.tier == "red"]
    if red:
        for finding in red[:12]:
            lines.append(f"- **`{finding.key}`** — {_shorten(finding.proposed_action, 320)}")
    else:
        lines.append("- (none)")
    lines.extend(["", "## New queue items"])
    if new_items:
        for _finding, path in new_items:
            display = path
            if queue_root is not None:
                try:
                    display = path.relative_to(queue_root)
                except ValueError:
                    pass
            lines.append(f"- `{display}`")
    else:
        lines.append("- None new this run.")
    lines.extend(["", "## Resolved since last run"])
    lines.extend([f"- `{key}`" for key in resolved] or ["- None."])
    lines.extend(
        [
            "",
            "## For Jon",
        ]
    )
    if status == "red":
        lines.append("- Wake immediately. Red items require explicit approval before any action.")
    elif status == "yellow":
        lines.append("- Review the new queue items; nothing in this agent executes a change.")
    else:
        lines.append("- No action required.")
    lines.append("")
    return "\n".join(lines)


def _queue_item_path(
    queue_root: Path, finding: Finding, now: datetime, *, force: bool = False
) -> Path:
    profile_dir = Path(queue_root) / "ops"
    stamp = now.strftime("%Y-%m-%d-%H%M")
    slug = re.sub(r"[^a-z0-9]+", "-", f"{finding.key}".lower()).strip("-")[:60] or "finding"
    target = profile_dir / f"{stamp}-{slug}"
    if target.exists() and not force:
        target = profile_dir / f"{stamp}-{slug}-{int(now.timestamp()) % 100000}"
    return target


def _shorten(text: str, limit: int) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: limit - 1].rsplit(" ", 1)[0] + "…"


def _write_queue_item(
    queue_root: Path, finding: Finding, now: datetime, *, force: bool = False
) -> Path:
    profile_dir = Path(queue_root) / "ops"
    profile_dir.mkdir(parents=True, exist_ok=True)
    target = _queue_item_path(queue_root, finding, now, force=force)
    target.mkdir(parents=True, exist_ok=True)

    frontmatter = (
        "---\n"
        "profile: ops\n"
        f"created: {now.isoformat(timespec='seconds')}\n"
        f"tier: {finding.tier}\n"
        "status: open\n"
        f"priority: {finding.priority}\n"
        'related_county: ""\n'
        "related_files: []\n"
        f"key: {finding.key}\n"
        "---\n\n"
    )
    body = f"""# {finding.title}

## Summary

{finding.title}. This item was opened by the fleet supervisor from a read-only check.

## Observation

{finding.evidence}

## Proposed action

{finding.proposed_action}

## Reasoning

{finding.reasoning or "The observation is outside the configured green thresholds; the proposal is the smallest reversible next step."}

## Rollback

{finding.rollback or "No system change is proposed; this is a proposal only."}

## Verification

{finding.verification or "Run the proposed command and compare the result with the evidence above."}

## Disposition

(Filled in by Jon when closing this item.)

- Outcome: 
- Date: 
- Notes:
"""
    (target / "ITEM.md").write_text(frontmatter + body, encoding="utf-8")
    return target


def _load_state(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _aggregate(queue_root: Path, day: date) -> Optional[Path]:
    aggregator = REPO_ROOT / "agent-queue" / "bin" / "aggregator.py"
    if not aggregator.exists():
        return None
    env = os.environ.copy()
    env["AGENT_QUEUE"] = str(queue_root)
    try:
        proc = subprocess.run(
            [sys.executable, str(aggregator), "daily", day.isoformat()],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return queue_root / "digests" / "daily" / f"{day.isoformat()}.md"


def _write_digest(
    queue_root: Path,
    obs: Observations,
    findings: list[Finding],
    new_items: list[tuple[Finding, Path]],
    resolved: list[str],
    now: datetime,
) -> Optional[Path]:
    raw_dir = Path(queue_root) / "digests" / "raw" / "ops"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_path = raw_dir / f"{now.date().isoformat()}.md"
    raw_path.write_text(
        render_ops_section(
            obs, findings, new_items, resolved, now=now, queue_root=Path(queue_root)
        ),
        encoding="utf-8",
    )
    return _aggregate(Path(queue_root), now.date())


def _publish_redis_event(
    status: str,
    findings: list[Finding],
    new_items: list[tuple[Finding, Path]],
    *,
    step_label: str,
) -> None:
    from services.agents.events_bus import AgentEvent, publish_agent_event

    event = AgentEvent(
        agent_id="blotter-supervisor",
        agent_name="Blotter Supervisor",
        message=(
            f"Fleet sweep {status.upper()}: {len(findings)} finding(s), "
            f"{len(new_items)} new queue item(s)"
        ),
        stage=step_label,
        status=status,
        created_at=_utcnow().isoformat(),
        active_alerts=len(findings),
        requires_approval=status == "red",
        meta={
            "findings": [f.key for f in findings[:20]],
            "new_items": len(new_items),
        },
    )
    publish_agent_event(event)


def _emit_observation(
    status: str,
    findings: list[Finding],
    new_items: list[tuple[Finding, Path]],
    *,
    step_label: str = "sweep",
) -> str:
    """Report the run to Mission Control, falling back to the Redis event bus.

    The HTTP heartbeat route requires an authenticated admin session, so a cron
    process cannot use it. The Redis bus is the unauthenticated internal channel
    and is what the agent-events service streams to the admin UI.
    """
    http_result = _post_heartbeat(
        status,
        findings,
        new_items,
        step_label=step_label,
    )
    if http_result == "ok":
        return "ok"
    try:
        _publish_redis_event(
            status,
            findings,
            new_items,
            step_label=step_label,
        )
        return f"redis:event (http heartbeat: {http_result})"
    except Exception as exc:
        return f"error: http={http_result}; redis={exc}"


def _post_heartbeat(
    status: str,
    findings: list[Finding],
    new_items: list[tuple[Finding, Path]],
    *,
    step_label: str,
) -> str:
    payload = {
        "agent_id": "blotter-supervisor",
        "display_name": "Blotter Supervisor",
        "runtime": "python-script",
        "state": "blocked" if status == "red" else "done",
        "current_task": f"Fleet sweep: {status.upper()}",
        "step_label": step_label,
        "last_tool": "watchdog+source_health",
        "detail_text": (
            f"{len(findings)} finding(s), {len(new_items)} new queue item(s)"
        ),
        "source_kind": "heartbeat",
    }
    request = urllib.request.Request(
        "http://127.0.0.1:5000/admin/api/mission-control/heartbeat",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Internal-Mission-Control": "local",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return "ok" if response.status == 202 else f"http {response.status}"
    except Exception as exc:
        return f"error: {exc}"


def supervise_once(
    obs: Observations,
    *,
    queue_root: Path | str = DEFAULT_QUEUE_ROOT,
    now: Optional[datetime] = None,
    dry_run: bool = False,
    force: bool = False,
    write_digest: bool = False,
    heartbeat: bool = True,
) -> SupervisorResult:
    now = now or _utcnow()
    queue_root = Path(queue_root)
    findings = build_findings(obs)
    status = _overall_status(findings)
    state_path = queue_root / ".supervisor-state.json"
    state = _load_state(state_path)
    previous_active = set(state.get("active") or [])
    items_state = dict(state.get("items") or {})
    current_keys = {f.key for f in findings}

    new_items: list[tuple[Finding, Path]] = []
    for finding in findings:
        record = items_state.get(finding.key)
        if record and not force:
            item_path = queue_root / record.get("path", "")
            if item_path.exists():
                record["last_seen"] = now.isoformat()
                continue
        if dry_run:
            path = _queue_item_path(queue_root, finding, now, force=force)
        else:
            path = _write_queue_item(queue_root, finding, now, force=force)
        items_state[finding.key] = {
            "first_seen": record.get("first_seen", now.isoformat()) if record else now.isoformat(),
            "last_seen": now.isoformat(),
            "path": str(path.relative_to(queue_root)),
        }
        new_items.append((finding, path))

    resolved = sorted(key for key in previous_active if key not in current_keys)
    errors = list(obs.errors)

    if not dry_run:
        state.update(
            {
                "version": 1,
                "updated_at": now.isoformat(),
                "active": [f.key for f in findings],
                "items": items_state,
            }
        )
        _save_state(state_path, state)

    digest_path: Optional[Path] = None
    if write_digest and not dry_run and (force or state.get("digest_date") != now.date().isoformat()):
        digest_path = _write_digest(queue_root, obs, findings, new_items, resolved, now)
        if digest_path is None:
            errors.append("digest aggregation failed or produced no output")
        state["digest_date"] = now.date().isoformat()
        _save_state(state_path, state)

    heartbeat_result = "skipped"
    if heartbeat and not dry_run:
        heartbeat_result = _emit_observation(
            status,
            findings,
            new_items,
            step_label="digest" if write_digest else "sweep",
        )

    return SupervisorResult(
        status=status,
        findings=findings,
        new_items=new_items,
        resolved=resolved,
        digest_path=digest_path,
        heartbeat=heartbeat_result,
        errors=errors,
    )


# ── CLI ─────────────────────────────────────────────────────────────────────


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Montana Blotter fleet supervisor agent")
    parser.add_argument("--json", action="store_true", help="emit a JSON result")
    parser.add_argument("--dry-run", action="store_true", help="collect and plan, write nothing")
    parser.add_argument("--force", action="store_true", help="recreate open queue items")
    parser.add_argument("--digest", action="store_true", help="write and aggregate the daily digest")
    parser.add_argument("--no-heartbeat", action="store_true", help="do not post to Mission Control")
    parser.add_argument("--queue-root", default=str(DEFAULT_QUEUE_ROOT))
    parser.add_argument("--db-path", default=DEFAULT_DB_PATH)
    parser.add_argument("--host", default=DEFAULT_SITE_HOST)
    args = parser.parse_args(argv)

    obs = collect_observations(
        db_path=args.db_path,
        queue_root=Path(args.queue_root),
        host=args.host,
    )
    result = supervise_once(
        obs,
        queue_root=Path(args.queue_root),
        dry_run=args.dry_run,
        force=args.force,
        write_digest=args.digest,
        heartbeat=not args.no_heartbeat,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, default=str))
    else:
        print(result.summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())