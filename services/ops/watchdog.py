#!/usr/bin/env python3
"""
Verify scheduled Montana Blotter jobs have produced recent log activity.
"""

from __future__ import annotations

import argparse
import json
import http.client
import os
import re
import socket
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config


ROOT = Path(__file__).resolve().parents[2]
SYSTEMD_SERVICE = "mtblotter.service"
AGENT_EVENTS_SERVICE = "montanablotter-agent-events.service"
WEB_SOCKET_PATH = Path("/tmp/montanablotter.sock")
WEB_REQUEST_PATH = "/healthz"
WEB_HOST = "127.0.0.1"
WEB_PORT = 5000


@dataclass(frozen=True)
class MonitoredJob:
    name: str
    log_path: Path
    max_age_hours: float
    cadence: str
    first_due_at: datetime | None = None


@dataclass(frozen=True)
class MonitoredStateJob:
    name: str
    max_age_hours: float
    cadence: str
    log_path: Path | None = None


LOGS = ROOT / "logs"

# Keep this tuple in sync with crontab.txt AND
# services.ops.cron_introspection.well_known_jobs().
# The drift test in tests/test_watchdog_drift.py enforces the contract:
# if a job is enabled in crontab AND has a well_known entry, it MUST be
# listed here.
JOBS: tuple[MonitoredJob, ...] = (
    # healthcheck_restart is silent on success (only logs on failure), so
    # the log file mtime is not a useful freshness signal. The real liveness
    # signal is the systemd service check below.
    MonitoredJob("email_worker", LOGS / "mail.log", 2, "every 15 minutes"),
    MonitoredJob("email_image_blotter", LOGS / "email_image_blotter.log", 2, "every 15 minutes"),
    MonitoredJob("disposition_watcher", LOGS / "disposition_watcher.log", 2, "every 15 minutes"),
    MonitoredJob("check_ads_health", LOGS / "ad_health.log", 4, "every 15 minutes"),
    MonitoredJob("meeting_source_alerts", LOGS / "meeting_source_alerts.log", 2, "every 30 minutes"),
    MonitoredJob("agendas_ingest", LOGS / "agendas_ingest.log", 8, "every 6 hours"),
    MonitoredJob("datasets_refresh", LOGS / "datasets_refresh.log", 24, "daily"),
    MonitoredJob("run_all_scrapers", LOGS / "run_all_scrapers.log", 8, "every 6 hours"),
    MonitoredJob("daily_blog_worker", LOGS / "daily_blog.log", 30, "daily"),
    MonitoredJob("court_refresh", LOGS / "court_refresh.log", 8, "every 6 hours"),
    MonitoredJob("backup_db", LOGS / "backup.log", 26, "daily"),
    MonitoredJob("news_planner", LOGS / "news_planner.log", 5, "every 3 hours"),
    MonitoredJob("news_writer_agent", LOGS / "news_writer.log", 5, "every 3 hours"),
    MonitoredJob("news_editor_agent", LOGS / "news_editor.log", 5, "every 3 hours"),
    # Jail roster ingestion jobs share logs/jail_booking_ingest.log; the file
    # mtime is updated whenever any county finishes, so a single threshold
    # covers the whole fleet.
    MonitoredJob("jail_booking_ingest_flathead", LOGS / "jail_booking_ingest.log", 5, "every 2 hours"),
    MonitoredJob("jail_booking_ingest_jefferson", LOGS / "jail_booking_ingest.log", 5, "every 2 hours"),
    MonitoredJob("jail_booking_ingest_yellowstone", LOGS / "jail_booking_ingest.log", 5, "every 2 hours"),
    MonitoredJob("jail_booking_ingest_sanders", LOGS / "jail_booking_ingest.log", 5, "every 2 hours"),
    MonitoredJob("jail_booking_ingest_ravalli", LOGS / "jail_booking_ingest.log", 5, "every 2 hours"),
    MonitoredJob("jail_booking_ingest_missoula", LOGS / "jail_booking_ingest.log", 5, "every 2 hours"),
    MonitoredJob("jail_booking_ingest_all", LOGS / "jail_booking_ingest.log", 2, "every 15 minutes"),
    MonitoredJob("jail_booking_ingest_cascade", LOGS / "jail_booking_ingest.log", 26, "daily"),
    MonitoredJob("jail_booking_ingest_hill", LOGS / "jail_booking_ingest.log", 2, "every 15 minutes"),
    MonitoredJob("jail_booking_ingest_valley", LOGS / "jail_booking_ingest.log", 26, "daily"),
    MonitoredJob("jail_booking_ingest_chouteau", LOGS / "jail_booking_ingest.log", 26, "daily"),
    MonitoredJob("jail_booking_ingest_glacier", LOGS / "jail_booking_ingest.log", 2, "every 15 minutes"),
    MonitoredJob("jail_booking_ingest_statewide_daily", LOGS / "jail_booking_ingest.log", 26, "daily"),
    MonitoredJob("lawyer_arrest_alerts_watcher", LOGS / "lawyer_arrest_alerts.log", 2, "every 15 minutes"),
    MonitoredJob("warrant_ingest", LOGS / "warrant_ingest.log", 8, "every 6 hours"),
    MonitoredJob("prune_page_views", LOGS / "prune_page_views.log", 26, "daily"),
    # Installed August 31, after the July slot; first scheduled run is October 1.
    MonitoredJob("seasonal_roundup", LOGS / "seasonal_roundup.log", 2256, "seasonal",
                 datetime(2026, 10, 1, 6, 15, tzinfo=timezone.utc)),
    MonitoredJob("odc_discipline_monthly", LOGS / "odc_discipline.log", 750, "monthly"),
    MonitoredJob("compress_mugshots", LOGS / "compress_mugshots.log", 26, "daily"),
    MonitoredJob("lea_normalize", LOGS / "lea_normalize.log", 1, "every 5 minutes"),
    MonitoredJob("lea_roster_ingest", LOGS / "lea_roster_ingest.log", 8, "every 4 hours"),
    MonitoredJob("missing_person_sync", LOGS / "missing_person_sync.log", 2, "every 15 minutes"),
    MonitoredJob("score_humor", LOGS / "score_humor.log", 2, "hourly"),
    MonitoredJob("morning_briefing", LOGS / "morning_briefing.log", 26, "daily"),
    MonitoredJob("run_civic_publish", LOGS / "civic-publish.log", 1, "every 10 minutes"),
    MonitoredJob("supreme_court_outcomes", LOGS / "supreme_court_outcomes.log", 26, "daily"),
    MonitoredJob("whitefish_fetcher", LOGS / "whitefish_fetcher.log", 2, "hourly"),
    MonitoredJob("bozeman_calls", LOGS / "bozeman_calls.log", 2, "hourly"),
    MonitoredJob("bozeman_crime", LOGS / "bozeman_crime.log", 2, "hourly"),
    MonitoredJob("missoula_public_report", LOGS / "missoula_fetcher.log", 2, "hourly"),
    MonitoredJob("sex_offender_sync", LOGS / "sex_offender_sync.log", 30, "twice daily"),
    MonitoredJob("sex_offender_source_alerts", LOGS / "sex_offender_source_alerts.log", 8, "every 6 hours"),
    MonitoredJob("front_page_photo", LOGS / "front_page_photo.log", 3, "hourly"),
)

# job_runner records completion and exit status, but that row can be the last
# failed run until the next success. Carry the log on the job so the
# supervisor's evidence shows where to look and how fresh it is;
# scheduled_job_state stays authoritative for last_status/last_exit_code.
STATE_JOBS: tuple[MonitoredStateJob, ...] = (
    MonitoredStateJob(
        "missoula_public_report",
        2,
        "hourly",
        log_path=LOGS / "missoula_fetcher.log",
    ),
)

SUCCESS_STATUSES = {"ok", "success"}


def _isoformat(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_job(job: MonitoredJob, now: datetime) -> dict[str, object]:
    exists = job.log_path.exists()
    modified_at = None
    age_hours = None
    status = "ok"

    if exists:
        modified_at = datetime.fromtimestamp(job.log_path.stat().st_mtime, tz=timezone.utc)
        age_hours = round((now - modified_at).total_seconds() / 3600, 2)
        if now - modified_at > timedelta(hours=job.max_age_hours):
            status = "stale"
    else:
        status = "missing"

    if not exists and job.first_due_at and now < job.first_due_at:
        status = "not_due"

    return {
        "first_due_at": _isoformat(job.first_due_at),
        "name": job.name,
        "kind": "job",
        "cadence": job.cadence,
        "log_path": str(job.log_path),
        "status": status,
        "max_age_hours": job.max_age_hours,
        "last_seen_at": _isoformat(modified_at),
        "age_hours": age_hours,
    }


def _parse_state_time(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        try:
            parsed = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# Read the log tail, not the whole file: logs can grow large, but freshness
# evidence only needs the newest job_finish line.
LOG_TAIL_BYTES = 64 * 1024
JOB_FINISH_RE = re.compile(
    r"^\[(?P<timestamp>[^\]]+)\]\s+job_finish\s+"
    r"status=(?P<status>\S+)"
    r"(?:\s+exit_code=(?P<exit_code>-?\d+))?",
    re.MULTILINE,
)


def _log_activity(log_path: Path | None, now: datetime) -> dict[str, object]:
    """Return log evidence for a state-tracked job.

    The file mtime and the newest job_finish line show whether the job has
    been producing output since the scheduled_job_state row was written. The
    row remains the authority for last_status/last_exit_code; a failed run
    that is newer than the last success still shows up here.
    """
    activity: dict[str, object] = {
        "log_path": str(log_path) if log_path else None,
        "log_mtime": None,
        "log_age_hours": None,
        "log_last_finish_at": None,
        "log_last_finish_status": None,
        "log_last_finish_exit_code": None,
    }
    if log_path is None:
        return activity
    try:
        stat = log_path.stat()
    except OSError:
        return activity

    mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    activity["log_mtime"] = _isoformat(mtime)
    activity["log_age_hours"] = round((now - mtime).total_seconds() / 3600, 2)

    try:
        with log_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - LOG_TAIL_BYTES))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return activity

    for match in JOB_FINISH_RE.finditer(tail):
        timestamp = _parse_state_time(match.group("timestamp"))
        activity["log_last_finish_at"] = (
            _isoformat(timestamp) if timestamp else match.group("timestamp")
        )
        activity["log_last_finish_status"] = match.group("status")
        exit_code = match.group("exit_code")
        activity["log_last_finish_exit_code"] = int(exit_code) if exit_code else None
    return activity


def _check_state_job(job: MonitoredStateJob, now: datetime) -> dict[str, object]:
    db_path = getattr(config, "DB_PATH", str(ROOT / "blotter.db"))
    activity = _log_activity(job.log_path, now)
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM scheduled_job_state WHERE job_name = ?",
            (job.name,),
        ).fetchone()
        conn.close()
    except sqlite3.Error as exc:
        return {
            "name": job.name,
            "kind": "job",
            "source": "scheduled_job_state",
            "cadence": job.cadence,
            "status": "error",
            "details": str(exc),
            "max_age_hours": job.max_age_hours,
            "last_seen_at": None,
            "age_hours": None,
            **activity,
        }

    if not row:
        return {
            "name": job.name,
            "kind": "job",
            "source": "scheduled_job_state",
            "cadence": job.cadence,
            "status": "missing",
            "details": "no scheduled_job_state row",
            "max_age_hours": job.max_age_hours,
            "last_seen_at": None,
            "age_hours": None,
            **activity,
        }

    finished_at = _parse_state_time(row["last_finished_at"])
    age_hours = None
    status = "ok"
    if finished_at is None:
        status = "missing"
    else:
        age_hours = round((now - finished_at).total_seconds() / 3600, 2)
        if now - finished_at > timedelta(hours=job.max_age_hours):
            status = "stale"
    last_status = (row["last_status"] or "").strip().lower()
    if last_status not in SUCCESS_STATUSES:
        status = "error"

    return {
        "name": job.name,
        "kind": "job",
        "source": "scheduled_job_state",
        "cadence": job.cadence,
        "status": status,
        "last_status": row["last_status"],
        "exit_code": row["last_exit_code"],
        "max_age_hours": job.max_age_hours,
        "last_seen_at": _isoformat(finished_at),
        "age_hours": age_hours,
        **activity,
    }


def _check_systemd_service() -> dict[str, object]:
    try:
        result = subprocess.run(
            [
                "systemctl",
                "show",
                SYSTEMD_SERVICE,
                "--property=ActiveState,SubState,ExecMainPID,ExecMainStatus",
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        return {
            "name": SYSTEMD_SERVICE,
            "kind": "service",
            "status": "missing",
            "details": "systemctl is not installed",
        }
    except subprocess.TimeoutExpired:
        return {
            "name": SYSTEMD_SERVICE,
            "kind": "service",
            "status": "error",
            "details": "systemctl timed out",
        }

    properties: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        properties[key] = value

    active_state = properties.get("ActiveState")
    sub_state = properties.get("SubState")
    pid = properties.get("ExecMainPID")
    exit_status = properties.get("ExecMainStatus")

    status = "ok" if result.returncode == 0 and active_state == "active" and sub_state == "running" else "error"
    details = f"active={active_state or 'unknown'} sub={sub_state or 'unknown'} pid={pid or 'unknown'} exit={exit_status or 'unknown'}"

    return {
        "name": SYSTEMD_SERVICE,
        "kind": "service",
        "status": status,
        "active_state": active_state,
        "sub_state": sub_state,
        "pid": pid,
        "exit_status": exit_status,
        "details": details,
    }


def _check_agent_events_service() -> dict[str, object]:
    try:
        result = subprocess.run(
            [
                "systemctl",
                "show",
                AGENT_EVENTS_SERVICE,
                "--property=ActiveState,SubState,ExecMainPID,ExecMainStatus",
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        return {
            "name": AGENT_EVENTS_SERVICE,
            "kind": "service",
            "status": "missing",
            "details": "systemctl is not installed",
        }
    except subprocess.TimeoutExpired:
        return {
            "name": AGENT_EVENTS_SERVICE,
            "kind": "service",
            "status": "error",
            "details": "systemctl timed out",
        }

    properties: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        properties[key] = value

    active_state = properties.get("ActiveState")
    sub_state = properties.get("SubState")
    pid = properties.get("ExecMainPID")
    exit_status = properties.get("ExecMainStatus")

    system_ok = result.returncode == 0 and active_state == "active" and sub_state == "running"
    details = f"active={active_state or 'unknown'} sub={sub_state or 'unknown'} pid={pid or 'unknown'} exit={exit_status or 'unknown'}"

    if system_ok:
        return {
            "name": AGENT_EVENTS_SERVICE,
            "kind": "service",
            "status": "ok",
            "active_state": active_state,
            "sub_state": sub_state,
            "pid": pid,
            "exit_status": exit_status,
            "details": details,
        }

    # The live instance may be a systemd user unit (sudo is scoped on this
    # box). Probe the HTTP API so the health check reflects the real service.
    try:
        connection = http.client.HTTPConnection("127.0.0.1", 8010, timeout=5)
        connection.request("GET", "/api/monitoring/agents/bootstrap")
        response = connection.getresponse()
        body = response.read()
        connection.close()
        if response.status == 200 and json.loads(body).get("ok") is True:
            return {
                "name": AGENT_EVENTS_SERVICE,
                "kind": "service",
                "status": "ok",
                "active_state": "user/http",
                "sub_state": "running",
                "pid": None,
                "exit_status": None,
                "details": "system unit inactive; HTTP bootstrap OK",
            }
    except Exception:
        pass

    return {
        "name": AGENT_EVENTS_SERVICE,
        "kind": "service",
        "status": "error",
        "active_state": active_state,
        "sub_state": sub_state,
        "pid": pid,
        "exit_status": exit_status,
        "details": details,
    }


def _check_web_service() -> dict[str, object]:
    started = datetime.now(timezone.utc)
    try:
        connection = http.client.HTTPConnection(WEB_HOST, WEB_PORT, timeout=10)
        connection.request("HEAD", WEB_REQUEST_PATH, headers={"Host": "mtblotter.com"})
        response = connection.getresponse()
        status_code = response.status
        status_line = f"HTTP/{response.version / 10:.1f} {status_code} {response.reason}"
        response.read()
        connection.close()
    except (OSError, http.client.HTTPException) as exc:
        return {
            "name": "web",
            "kind": "service",
            "status": "error",
            "target": f"http://{WEB_HOST}:{WEB_PORT}{WEB_REQUEST_PATH}",
            "details": str(exc),
        }

    elapsed_ms = round((datetime.now(timezone.utc) - started).total_seconds() * 1000, 2)
    status = "ok" if status_code is not None and 200 <= status_code < 400 else "error"

    return {
        "name": "web",
        "kind": "service",
        "status": status,
        "target": f"http://{WEB_HOST}:{WEB_PORT}{WEB_REQUEST_PATH}",
        "status_line": status_line,
        "status_code": status_code,
        "response_ms": elapsed_ms,
        "details": status_line,
    }


def run_watchdog() -> tuple[int, dict[str, object]]:
    now = datetime.now(timezone.utc)
    state_names = {job.name for job in STATE_JOBS}
    job_checks = [
        *[_check_job(job, now) for job in JOBS if job.name not in state_names],
        *[_check_state_job(job, now) for job in STATE_JOBS],
    ]
    service_checks = [_check_systemd_service(), _check_agent_events_service(), _check_web_service()]
    checks = [*service_checks, *job_checks]
    failing = [item for item in checks if item["status"] not in {"ok", "not_due"}]
    payload = {
        "checked_at": _isoformat(now),
        "job_count": len(job_checks),
        "service_count": len(service_checks),
        "failing_count": len(failing),
        "failing_jobs": [item["name"] for item in job_checks if item["status"] not in {"ok", "not_due"}],
        "failing_services": [item["name"] for item in service_checks if item["status"] not in {"ok", "not_due"}],
        "status": "ok" if not failing else "error",
        "service_checks": service_checks,
        "job_checks": job_checks,
        "checks": checks,
    }
    return (1 if failing else 0), payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Check that scheduled Montana Blotter jobs are still running.")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of plaintext.")
    args = parser.parse_args()

    exit_code, payload = run_watchdog()
    if args.json:
        print(json.dumps(payload, indent=2))
        return exit_code

    checked_at = payload["checked_at"]
    print(
        f"[script_watchdog] checked_at={checked_at} services={payload['service_count']} "
        f"jobs={payload['job_count']} failing={payload['failing_count']}"
    )
    for item in payload["checks"]:
        if item["kind"] == "job":
            age = item["age_hours"]
            age_label = "n/a" if age is None else f"{age:.2f}h"
            source = item.get("source", "log")
            location = item.get("log_path") or source
            print(
                f"- {item['name']}: status={item['status']} cadence={item['cadence']} "
                f"last_seen={item['last_seen_at'] or 'missing'} age={age_label} "
                f"source={location}"
            )
            continue

        print(f"- {item['name']}: status={item['status']} {item['details']}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
