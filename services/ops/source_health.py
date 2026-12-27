"""
Per-source freshness and parsed-field completeness telemetry.

Every enabled ingest source gets one row per check in ``source_health_snapshots``:

* ``last_new_record_at`` -- when the source first produced a row that was not
  already in the database (not merely when it was re-fetched).
* ``http_status`` / ``http_note`` -- result of a lightweight live probe of the
  source URL (throttled per family).
* completeness rates over recent parsed rows -- e.g. the share of jail bookings
  with real (non-stubbed) charges, or blotter rows with a non-empty detail.

A source is ``stale`` when its last new record is older than the family's stale
window (24h warning / 48h stale for county-facing jail and blotter feeds),
``incomplete`` when a completeness metric is below its floor or has dropped
sharply from its own baseline, and ``failing`` on HTTP 5xx/network errors.

Run the collector with::

    python -m services.ops.source_health            # probe due sources, store, print
    python -m services.ops.source_health --json     # machine-readable
    python -m services.ops.source_health --no-probe # reuse cached HTTP results

The alert evaluator lives in :mod:`services.alerts.source_health`.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import requests

import config

DB_PATH = os.environ.get("MB_DB_PATH", config.DB_PATH)

USER_AGENT = (
    "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com) "
    "source-health-check"
)
PROBE_TIMEOUT_SECONDS = 12
PROBE_WORKERS = 8

RECENT_DAYS = 30
BASELINE_DAYS = 90
BASELINE_MIN_SNAPSHOTS = 3

# Errors that mean "the agency/portal blocks us" rather than "our parser broke".
# Mirrors the patterns in scripts/ops/check_jail_freshness.py.
EXTERNAL_ERROR_PATTERNS = (
    "disabled by the agency",
    "api endpoint not found",
    "maintenance mode",
    "returned html instead of json",
    "site times out",
    "connection aborted",
    "max retries exceeded",
    "temporarily unavailable",
    "403",
    "404",
    "476",
)

# Phrases some publishers use instead of charge text. Treat these as unknown,
# not as parsed charges.
CHARGES_STUB_PATTERNS = (
    "charge details available",
    "charge details are available",
    "available on the official",
    "see official",
    "no charges available",
    "charge information not available",
    "details available on the official",
    "charges not available",
)


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourcePolicy:
    family: str
    stale_hours: float
    warning_hours: float
    min_rates: dict[str, float]
    completeness_drop: float = 0.25
    min_recent_rows: int = 5
    probe_interval_hours: float = 24
    grace_hours: float = 168


POLICIES: dict[str, SourcePolicy] = {
    # County jail rosters: a missed day is notable, two is an alert.
    "jail": SourcePolicy(
        family="jail",
        stale_hours=48,
        warning_hours=24,
        min_rates={
            "charges_known_rate": 0.20,
            "name_known_rate": 0.95,
            "agency_known_rate": 0.95,
        },
        min_recent_rows=5,
        probe_interval_hours=6,
        grace_hours=72,
    ),
    # Police blotters: same county-facing cadence.
    "blotter": SourcePolicy(
        family="blotter",
        stale_hours=48,
        warning_hours=24,
        min_rates={
            "details_known_rate": 0.80,
            "incident_type_known_rate": 0.50,
        },
        min_recent_rows=5,
        probe_interval_hours=24,
        grace_hours=72,
    ),
    # Statewide court feeds: not every court publishes daily.
    "court": SourcePolicy(
        family="court",
        stale_hours=72,
        warning_hours=48,
        min_rates={
            "charges_known_rate": 0.50,
            "disposition_known_rate": 0.50,
            "defendant_known_rate": 0.95,
        },
        min_recent_rows=3,
        probe_interval_hours=24,
        grace_hours=72,
    ),
    # Code enforcement / civil filings / license boards: weekly or slower.
    "code_violations": SourcePolicy(
        family="code_violations",
        stale_hours=168,
        warning_hours=72,
        min_rates={
            "description_known_rate": 0.50,
            "violation_type_known_rate": 0.50,
        },
        min_recent_rows=3,
        probe_interval_hours=24,
        grace_hours=168,
    ),
    "civil_filings": SourcePolicy(
        family="civil_filings",
        stale_hours=168,
        warning_hours=72,
        min_rates={
            "caption_known_rate": 0.95,
            "defendant_name_known_rate": 0.50,
        },
        min_recent_rows=3,
        probe_interval_hours=24,
        grace_hours=168,
    ),
    "license_sanctions": SourcePolicy(
        family="license_sanctions",
        stale_hours=168,
        warning_hours=72,
        min_rates={
            "action_taken_known_rate": 0.50,
            "description_known_rate": 0.50,
        },
        min_recent_rows=3,
        probe_interval_hours=24,
        grace_hours=168,
    ),
}


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed = datetime.strptime(raw[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_ts(value: Optional[datetime]) -> Optional[str]:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else None


def _max_ts(*values: Any) -> Optional[str]:
    parsed = [(dt, raw) for dt, raw in ((_parse_ts(v), v) for v in values) if dt]
    if not parsed:
        return None
    return _format_ts(max(dt for dt, _ in parsed))


def _age_hours(value: Any, now: datetime) -> Optional[float]:
    dt = _parse_ts(value)
    if dt is None:
        return None
    return round((now - dt).total_seconds() / 3600.0, 2)


def _rate(numerator: int, denominator: int) -> Optional[float]:
    return round(numerator / denominator, 4) if denominator else None


def _query(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    try:
        return list(conn.execute(sql, tuple(params)).fetchall())
    except sqlite3.Error:
        return []


def _is_stub_charges(value: Any) -> bool:
    if value is None:
        return False
    text = str(value).strip().lower()
    if not text:
        return False
    return any(pattern in text for pattern in CHARGES_STUB_PATTERNS)


def _known(value: Any) -> bool:
    return value is not None and bool(str(value).strip())


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class SourceHealth:
    source_key: str
    family: str
    county: str
    name: str
    url: Optional[str] = None
    enabled: bool = True
    status: str = "unknown"
    last_new_record_at: Optional[str] = None
    last_fetch_at: Optional[str] = None
    created_at: Optional[str] = None
    last_error: Optional[str] = None
    http_status: Optional[int] = None
    http_note: Optional[str] = None
    rows_total: int = 0
    rows_recent: int = 0
    metrics: dict[str, Optional[float]] = field(default_factory=dict)
    baseline_metrics: dict[str, Optional[float]] = field(default_factory=dict)
    last_fetch_count: Optional[int] = None
    zero_fetch_streak: int = 0
    issues: list[str] = field(default_factory=list)
    snapshot_id: Optional[int] = None
    checked_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["issues"] = list(self.issues)
        return data


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_health_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_key TEXT NOT NULL,
            family TEXT NOT NULL,
            county TEXT NOT NULL,
            name TEXT NOT NULL,
            source_url TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL,
            last_new_record_at TEXT,
            last_fetch_at TEXT,
            created_at TEXT,
            last_error TEXT,
            http_status INTEGER,
            http_note TEXT,
            rows_total INTEGER NOT NULL DEFAULT 0,
            rows_recent INTEGER NOT NULL DEFAULT 0,
            metrics_json TEXT NOT NULL DEFAULT '{}',
            issues_json TEXT NOT NULL DEFAULT '[]',
            checked_at TEXT NOT NULL
        )
        """
    )
    # Additive columns: distinguish a source that returned zero rows from one
    # that simply has no new rows since its last successful fetch.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(source_health_snapshots)").fetchall()}
    if "last_fetch_count" not in columns:
        conn.execute("ALTER TABLE source_health_snapshots ADD COLUMN last_fetch_count INTEGER")
    if "zero_fetch_streak" not in columns:
        conn.execute("ALTER TABLE source_health_snapshots ADD COLUMN zero_fetch_streak INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_source_health_snapshots_key "
        "ON source_health_snapshots(source_key, id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_health_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_key TEXT NOT NULL,
            alert_kind TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'open',
            name TEXT NOT NULL DEFAULT '',
            county TEXT NOT NULL DEFAULT '',
            summary TEXT,
            first_detected_at TEXT DEFAULT (datetime('now')),
            last_detected_at TEXT DEFAULT (datetime('now')),
            last_sent_at TEXT,
            resolved_at TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_source_health_alerts_open "
        "ON source_health_alerts(source_key, alert_kind, state)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_source_health_alerts_open_unique "
        "ON source_health_alerts(source_key, alert_kind) WHERE state = 'open'"
    )
    # Migration for databases created before name/county were added.
    for column, ddl in (("name", "TEXT NOT NULL DEFAULT ''"), ("county", "TEXT NOT NULL DEFAULT ''")):
        try:
            conn.execute(f"ALTER TABLE source_health_alerts ADD COLUMN {column} {ddl}")
        except sqlite3.OperationalError:
            pass
    conn.commit()


# ---------------------------------------------------------------------------
# Completeness
# ---------------------------------------------------------------------------


def _jail_metrics_window(
    conn: sqlite3.Connection, source_id: int, cutoff: Optional[str]
) -> dict[str, Optional[float]]:
    sql = """
        SELECT charges_summary, booking_at, release_at, person_name, arresting_agency, facility_name
        FROM jail_bookings
        WHERE source_id = ?
    """
    params: list[object] = [source_id]
    if cutoff:
        sql += " AND first_seen_at >= ?"
        params.append(cutoff)
    rows = _query(conn, sql, params)
    total = len(rows)
    charges = sum(1 for r in rows if _known(r["charges_summary"]) and not _is_stub_charges(r["charges_summary"]))
    names = sum(1 for r in rows if _known(r["person_name"]))
    dates = sum(
        1
        for r in rows
        if _known(r["booking_at"]) or _known(r["release_at"])
    )
    agency = sum(
        1
        for r in rows
        if _known(r["arresting_agency"]) or _known(r["facility_name"])
    )
    return {
        "charges_known_rate": _rate(charges, total),
        "date_known_rate": _rate(dates, total),
        "name_known_rate": _rate(names, total),
        "agency_known_rate": _rate(agency, total),
    }


def _jail_metrics(conn: sqlite3.Connection, source_id: int, now: datetime) -> dict[str, Optional[float]]:
    cutoff = (now - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    return _jail_metrics_window(conn, source_id, cutoff)


def _jail_metrics_all(conn: sqlite3.Connection, source_id: int) -> dict[str, Optional[float]]:
    return _jail_metrics_window(conn, source_id, None)


def _records_metrics(
    conn: sqlite3.Connection,
    county: str,
    now: datetime,
    days: Optional[int] = RECENT_DAYS,
) -> dict[str, Optional[float]]:
    sql = "SELECT incident_type, details FROM records WHERE county = ?"
    params: list[object] = [county]
    if days is not None:
        cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        sql += " AND created_at >= ?"
        params.append(cutoff)
    rows = _query(conn, sql, params)
    total = len(rows)
    details = sum(1 for r in rows if _known(r["details"]))
    incident_types = sum(1 for r in rows if _known(r["incident_type"]))
    return {
        "details_known_rate": _rate(details, total),
        "incident_type_known_rate": _rate(incident_types, total),
    }


def _court_metrics(
    conn: sqlite3.Connection,
    court_id: int,
    now: datetime,
    days: Optional[int] = RECENT_DAYS,
) -> dict[str, Optional[float]]:
    sql = """
        SELECT charges_text, disposition, defendant_name
        FROM court_cases
        WHERE court_id = ?
    """
    params: list[object] = [court_id]
    if days is not None:
        cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        sql += " AND created_at >= ?"
        params.append(cutoff)
    rows = _query(conn, sql, params)
    total = len(rows)
    charges = sum(1 for r in rows if _known(r["charges_text"]))
    dispositions = sum(1 for r in rows if _known(r["disposition"]))
    defendants = sum(1 for r in rows if _known(r["defendant_name"]))
    return {
        "charges_known_rate": _rate(charges, total),
        "disposition_known_rate": _rate(dispositions, total),
        "defendant_known_rate": _rate(defendants, total),
    }


def _generic_recent_count(
    conn: sqlite3.Connection,
    table: str,
    source_column: str,
    source_id: int,
    now: datetime,
) -> int:
    cutoff = (now - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = _query(
        conn,
        f"SELECT COUNT(*) AS n FROM {table} WHERE {source_column} = ? AND created_at >= ?",
        (source_id, cutoff),
    )
    return int(rows[0]["n"] or 0) if rows else 0


def _generic_metrics(
    conn: sqlite3.Connection,
    table: str,
    source_column: str,
    source_id: int,
    fields: list[str],
    now: datetime,
    days: Optional[int] = RECENT_DAYS,
) -> dict[str, Optional[float]]:
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S") if days is not None else None
    select_cols = ", ".join(f'"{f}"' for f in fields)
    sql = f"SELECT {select_cols} FROM {table} WHERE {source_column} = ?"
    params: list[object] = [source_id]
    if cutoff:
        sql += " AND created_at >= ?"
        params.append(cutoff)
    rows = _query(conn, sql, params)
    total = len(rows)
    return {f"{f}_known_rate": _rate(sum(1 for r in rows if _known(r[f])), total) for f in fields}


# ---------------------------------------------------------------------------
# Source collectors
# ---------------------------------------------------------------------------


def _base_source(
    *,
    source_key: str,
    family: str,
    county: str,
    name: str,
    url: Optional[str],
    enabled: bool,
    created_at: Optional[str],
    last_fetch_at: Optional[str],
    last_error: Optional[str],
    last_new_record_at: Optional[str],
    rows_total: int,
    rows_recent: int,
    metrics: dict[str, Optional[float]],
    baseline_metrics: dict[str, Optional[float]],
    now: datetime,
    conn: sqlite3.Connection,
    last_fetch_count: Optional[int] = None,
    zero_fetch_streak: int = 0,
) -> SourceHealth:
    policy = POLICIES[family]
    item = SourceHealth(
        source_key=source_key,
        family=family,
        county=county,
        name=name,
        url=url,
        enabled=enabled,
        last_new_record_at=last_new_record_at,
        last_fetch_at=last_fetch_at,
        created_at=created_at,
        last_error=last_error,
        rows_total=rows_total,
        rows_recent=rows_recent,
        metrics=metrics,
        baseline_metrics=baseline_metrics,
        last_fetch_count=last_fetch_count,
        zero_fetch_streak=zero_fetch_streak,
        checked_at=_format_ts(now),
    )
    item.status = _classify(item, policy, now)
    item.issues = _completeness_issues(item, policy, now, conn, baseline_override=baseline_metrics)
    if item.issues and item.status in {"ok", "lagging"}:
        item.status = "incomplete"
    elif item.status in {"ok", "lagging"} and _http_failure(item):
        item.status = "failing"
    elif item.status == "ok" and _http_failure(item):
        item.status = "degraded"
    return item


def _http_failure(item: SourceHealth) -> bool:
    if item.http_status is not None and item.http_status >= 500:
        return True
    note = (item.http_note or "").lower()
    return bool(note) and ("timeout" in note or "connection" in note or "timed out" in note)


def _classify(item: SourceHealth, policy: SourcePolicy, now: datetime) -> str:
    if not item.enabled:
        return "disabled"

    last_new = _age_hours(item.last_new_record_at, now)
    last_fetch = _age_hours(item.last_fetch_at, now)

    if last_new is None:
        if item.rows_total == 0:
            created_age = _age_hours(item.created_at, now)
            if created_age is not None and created_age < policy.grace_hours:
                return "pending"
            if last_fetch is not None and last_fetch < policy.grace_hours:
                return "pending"
            return "never_run"
        # Rows exist but none have a usable first-seen timestamp.
        return "stale"

    if last_new > policy.stale_hours:
        return "stale"
    if last_new > policy.warning_hours:
        return "lagging"
    if last_fetch is not None and last_fetch > policy.stale_hours * 2:
        # The feed is producing rows through some other path but the tracked
        # source endpoint has been dark for a long time; surface it.
        return "lagging"
    return "ok"


def _completeness_issues(
    item: SourceHealth,
    policy: SourcePolicy,
    now: datetime,
    conn: sqlite3.Connection,
    baseline_override: dict[str, Optional[float]] | None = None,
) -> list[str]:
    issues: list[str] = []
    baseline = _baseline_metrics(conn, item.source_key, now, exclude_id=item.snapshot_id) or dict(
        baseline_override or {}
    )
    for metric, floor in policy.min_rates.items():
        rate = item.metrics.get(metric)
        if rate is None:
            continue
        if item.rows_recent < policy.min_recent_rows:
            continue
        if rate >= floor:
            continue
        base = baseline.get(metric)
        if base is not None and rate >= base - policy.completeness_drop:
            # Known-low publisher: only alert on a fresh drop.
            continue
        if base is None:
            issues.append(f"{metric} {rate:.0%} (floor {floor:.0%})")
        else:
            issues.append(
                f"{metric} {rate:.0%} (floor {floor:.0%}, baseline {base:.0%})"
            )
    return issues


def _baseline_metrics(
    conn: sqlite3.Connection,
    source_key: str,
    now: datetime,
    exclude_id: Optional[int] = None,
) -> dict[str, float]:
    """Median completeness per metric from prior snapshots in the last 90 days."""
    cutoff = (now - timedelta(days=BASELINE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    params: list[Any] = [source_key, cutoff, _format_ts(now)]
    sql = """
        SELECT metrics_json, checked_at
        FROM source_health_snapshots
        WHERE source_key = ? AND checked_at >= ? AND checked_at < ?
    """
    if exclude_id is not None:
        sql += " AND id < ?"
        params.append(exclude_id)
    sql += " ORDER BY id DESC"
    rows = _query(conn, sql, params)
    values: dict[str, list[float]] = {}
    for row in rows:
        try:
            metrics = json.loads(row["metrics_json"] or "{}")
        except json.JSONDecodeError:
            continue
        for metric, rate in metrics.items():
            if isinstance(rate, (int, float)):
                values.setdefault(metric, []).append(float(rate))
    if len(rows) < BASELINE_MIN_SNAPSHOTS:
        return {}
    return {metric: round(float(statistics.median(vals)), 4) for metric, vals in values.items() if vals}


def _collect_jail(conn: sqlite3.Connection, now: datetime, probe: bool) -> list[SourceHealth]:
    sources = _query(
        conn,
        """
        SELECT id, county_slug, county_name, facility_name, roster_url, is_enabled,
               last_checked_at, last_success_at, latest_error, created_at
        FROM jail_booking_sources
        ORDER BY county_name
        """,
    )
    if not sources:
        return []

    aggregates = {
        r["source_id"]: r
        for r in _query(
            conn,
            """
            SELECT source_id, COUNT(*) AS n, MAX(first_seen_at) AS last_first
            FROM jail_bookings GROUP BY source_id
            """,
        )
    }
    new_runs = {
        r["source_id"]: r
        for r in _query(
            conn,
            """
            SELECT source_id, MAX(completed_at) AS last_new_run
            FROM jail_booking_runs
            WHERE new_count > 0
            GROUP BY source_id
            """,
        )
    }
    latest_runs = {
        r["source_id"]: r
        for r in _query(
            conn,
            """
            SELECT r.*
            FROM jail_booking_runs r
            JOIN (SELECT source_id, MAX(id) AS max_id FROM jail_booking_runs GROUP BY source_id) x
              ON x.max_id = r.id
            """,
        )
    }

    out: list[SourceHealth] = []
    for row in sources:
        source_id = row["id"]
        agg = aggregates.get(source_id)
        run = new_runs.get(source_id)
        latest = latest_runs.get(source_id)
        rows_total = int(agg["n"] or 0) if agg else 0
        last_new = _max_ts(
            run["last_new_run"] if run else None,
            agg["last_first"] if agg else None,
        )
        last_fetch = _max_ts(row["last_checked_at"], row["last_success_at"])
        if last_fetch is None and latest is not None:
            last_fetch = _format_ts(_parse_ts(latest["completed_at"]))
        last_error = row["latest_error"] or (
            latest["notes"]
            if latest is not None and str(latest["status"]).lower() != "success"
            else None
        )
        if last_error and any(p in str(last_error).lower() for p in EXTERNAL_ERROR_PATTERNS):
            # External blocks are visible in telemetry but are not our parser
            # failing; do not page the operator about them.
            status = "blocked"
        else:
            status = None

        metrics = _jail_metrics(conn, source_id, now)
        baseline_metrics = _jail_metrics_all(conn, source_id)
        rows_recent = _jail_recent_count(conn, source_id, now)
        zero_streak, last_fetch_count = _jail_zero_fetch_stats(conn, source_id, now)
        item = _base_source(
            source_key=f"jail:{row['county_slug']}",
            family="jail",
            county=row["county_name"],
            name=row["facility_name"] or row["county_name"],
            url=row["roster_url"],
            enabled=bool(row["is_enabled"]),
            created_at=row["created_at"],
            last_fetch_at=last_fetch,
            last_error=last_error,
            last_new_record_at=last_new,
            rows_total=rows_total,
            rows_recent=rows_recent,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            now=now,
            conn=conn,
            last_fetch_count=last_fetch_count,
            zero_fetch_streak=zero_streak,
        )
        if zero_streak >= 3 and last_fetch_count == 0 and item.status != "blocked":
            item.issues.append(f"0 fetched in {zero_streak} consecutive successful runs")
            if item.status in {"ok", "lagging"}:
                item.status = "incomplete"
        if status == "blocked":
            item.status = "blocked"
            item.issues = []
        out.append(item)
    return out


def _jail_zero_fetch_stats(
    conn: sqlite3.Connection, source_id: int, now: datetime
) -> tuple[int, Optional[int]]:
    """Return consecutive successful zero-row runs and the latest fetched count.

    A zero-fetch streak is different from a stale last-new timestamp: the
    collector can still be running successfully while the agency page returns
    an empty roster (or the parser drops every row).  We only count successful
    runs, so skipped/failed runs do not inflate the streak.
    """
    rows = _query(
        conn,
        """
        SELECT fetched_count, status, started_at, completed_at
        FROM jail_booking_runs
        WHERE source_id = ?
        ORDER BY id DESC
        LIMIT 20
        """,
        (source_id,),
    )
    streak = 0
    last_count: Optional[int] = None
    for row in rows:
        count = int(row["fetched_count"] or 0)
        if last_count is None:
            last_count = count
        status = str(row["status"] or "success").strip().lower()
        if status not in {"success", "ok", "dry_run", "dry-run"}:
            break
        if count == 0:
            streak += 1
        else:
            break
    return streak, last_count


def _apply_zero_fetch_issues(items: list[SourceHealth]) -> None:
    """Re-apply zero-fetch issues after the final classification pass.

    collect recomputes issues after HTTP probes, which would otherwise drop
    the zero-fetch diagnosis appended while collecting jail sources.
    """
    for item in items:
        if item.family != "jail" or item.status == "blocked":
            continue
        if item.zero_fetch_streak >= 3 and item.last_fetch_count == 0:
            issue = f"0 fetched in {item.zero_fetch_streak} consecutive successful runs"
            if issue not in item.issues:
                item.issues.append(issue)
            if item.status in {"ok", "lagging"}:
                item.status = "incomplete"


def _jail_recent_count(conn: sqlite3.Connection, source_id: int, now: datetime) -> int:
    cutoff = (now - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = _query(
        conn,
        "SELECT COUNT(*) AS n FROM jail_bookings WHERE source_id = ? AND first_seen_at >= ?",
        (source_id, cutoff),
    )
    return int(rows[0]["n"] or 0) if rows else 0


# Blotter source registry. source_type is the value in source_documents /
# blotters; county is the county whose records feed this source.
BLOTTER_SOURCES: tuple[dict[str, str], ...] = (
    {
        "source_key": "blotter:gallatin-bozeman-calls",
        "county": "Gallatin",
        "name": "Bozeman PD Calls for Service",
        "source_type": "bozeman_calls_for_service",
        "url": "https://www.bozeman.net/departments/police/crime-information/police-call-logs/30-day-call-log",
    },
    {
        "source_key": "blotter:gallatin-bozeman-crime",
        "county": "Gallatin",
        "name": "Bozeman PD Daily Case Reports",
        "source_type": "bozeman_daily_case_reports",
        "url": "https://bozeman.maps.arcgis.com/apps/dashboards/38247556995340e6b796a9e53c15ae1f",
    },
    {
        "source_key": "blotter:missoula-public-report",
        "county": "Missoula",
        "name": "Missoula County Daily Public Report",
        "source_type": "missoula_public_report",
        "url": "https://webapps.missoulacounty.us/dailypublicreport/",
    },
    {
        "source_key": "blotter:flathead-whitefish-pdf",
        "county": "Flathead",
        "name": "Whitefish PD Blotter (PDF)",
        "source_type": "whitefish_pdf",
        "url": "https://www.cityofwhitefish.gov/688/Police-Blotter",
    },
    {
        "source_key": "blotter:yellowstone-billings-nibrs",
        "county": "Yellowstone",
        "name": "Billings NIBRS Incident Reports",
        "source_type": "billings_incident_reports",
        "url": "https://billingsgis.com/hosting/rest/services/Hosted/Crimes_dashboardview_b63116d79f0e4b4b82e3493aa124d6b6/FeatureServer/0",
    },
    {
        "source_key": "blotter:hill-havre-email",
        "county": "Hill",
        "name": "Hill/Havre Daily Roster (email DOCX)",
        "source_type": "imap_pdf",
        "url": None,
    },
)


def _collect_blotters(conn: sqlite3.Connection, now: datetime, probe: bool) -> list[SourceHealth]:
    out: list[SourceHealth] = []
    for entry in BLOTTER_SOURCES:
        source_type = entry["source_type"]
        county = entry["county"]
        docs = _query(
            conn,
            "SELECT MAX(created_at) AS m FROM source_documents WHERE source_type = ?",
            (source_type,),
        )
        uploads = _query(
            conn,
            "SELECT MAX(upload_date) AS m FROM blotters WHERE source_type = ?",
            (source_type,),
        )
        # Whitefish PDFs are stored under 'pdf' in blotters but 'whitefish_pdf'
        # in source_documents; fall back to the generic type when needed.
        if source_type == "whitefish_pdf":
            uploads = _query(
                conn,
                "SELECT MAX(upload_date) AS m FROM blotters WHERE source_type = 'pdf'",
            )
        last_fetch = _max_ts(
            docs[0]["m"] if docs else None,
            uploads[0]["m"] if uploads else None,
        )
        records = _query(
            conn,
            "SELECT MAX(created_at) AS last_new, COUNT(*) AS n FROM records WHERE county = ?",
            (county,),
        )
        last_new = records[0]["last_new"] if records else None
        rows_total = int(records[0]["n"] or 0) if records else 0
        metrics = _records_metrics(conn, county, now)
        baseline_metrics = _records_metrics(conn, county, now, days=None)
        rows_recent = _records_recent_count(conn, county, now)
        item = _base_source(
            source_key=entry["source_key"],
            family="blotter",
            county=county,
            name=entry["name"],
            url=entry["url"],
            enabled=True,
            created_at=None,
            last_fetch_at=last_fetch,
            last_error=None,
            last_new_record_at=last_new,
            rows_total=rows_total,
            rows_recent=rows_recent,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            now=now,
            conn=conn,
        )
        out.append(item)
    return out


def _records_recent_count(conn: sqlite3.Connection, county: str, now: datetime) -> int:
    cutoff = (now - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = _query(
        conn,
        "SELECT COUNT(*) AS n FROM records WHERE county = ? AND created_at >= ?",
        (county, cutoff),
    )
    return int(rows[0]["n"] or 0) if rows else 0


def _collect_courts(conn: sqlite3.Connection, now: datetime, probe: bool) -> list[SourceHealth]:
    sources = _query(
        conn,
        """
        SELECT id, slug, name, source_url, status, last_scraped_at, last_success_at,
               last_error, created_at
        FROM court_sources
        ORDER BY name
        """,
    )
    if not sources:
        return []
    cases = {
        r["court_id"]: r
        for r in _query(
            conn,
            """
            SELECT court_id, COUNT(*) AS n, MAX(created_at) AS last_created
            FROM court_cases GROUP BY court_id
            """,
        )
    }
    out: list[SourceHealth] = []
    for row in sources:
        agg = cases.get(row["id"])
        rows_total = int(agg["n"] or 0) if agg else 0
        last_new = agg["last_created"] if agg else None
        last_fetch = _max_ts(row["last_scraped_at"], row["last_success_at"])
        metrics = _court_metrics(conn, int(row["id"]), now)
        baseline_metrics = _court_metrics(conn, int(row["id"]), now, days=None)
        rows_recent = _court_recent_count(conn, int(row["id"]), now)
        item = _base_source(
            source_key=f"court:{row['slug']}",
            family="court",
            county="Montana",
            name=row["name"],
            url=row["source_url"],
            enabled=str(row["status"]).lower() in {"active", "enabled", "ok"},
            created_at=row["created_at"],
            last_fetch_at=last_fetch,
            last_error=row["last_error"],
            last_new_record_at=last_new,
            rows_total=rows_total,
            rows_recent=rows_recent,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            now=now,
            conn=conn,
        )
        out.append(item)
    return out


def _court_recent_count(conn: sqlite3.Connection, court_id: int, now: datetime) -> int:
    cutoff = (now - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows = _query(
        conn,
        "SELECT COUNT(*) AS n FROM court_cases WHERE court_id = ? AND created_at >= ?",
        (court_id, cutoff),
    )
    return int(rows[0]["n"] or 0) if rows else 0


def _collect_code_violations(conn: sqlite3.Connection, now: datetime, probe: bool) -> list[SourceHealth]:
    sources = _query(
        conn,
        """
        SELECT id, source_key, display_name, portal_url, is_enabled,
               last_checked_at, last_success_at, latest_error, created_at
        FROM code_violation_sources
        ORDER BY display_name
        """,
    )
    if not sources:
        return []
    counts = {
        r["source_id"]: r
        for r in _query(
            conn,
            "SELECT source_id, COUNT(*) AS n, MAX(first_seen_at) AS last_first FROM code_violations GROUP BY source_id",
        )
    }
    out: list[SourceHealth] = []
    for row in sources:
        agg = counts.get(row["id"])
        rows_total = int(agg["n"] or 0) if agg else 0
        metrics = _generic_metrics(
            conn,
            "code_violations",
            "source_id",
            int(row["id"]),
            ["violation_type", "description"],
            now,
        )
        baseline_metrics = _generic_metrics(
            conn,
            "code_violations",
            "source_id",
            int(row["id"]),
            ["violation_type", "description"],
            now,
            days=None,
        )
        rows_recent = _generic_recent_count(
            conn, "code_violations", "source_id", int(row["id"]), now
        )
        item = _base_source(
            source_key=f"code:{row['source_key']}",
            family="code_violations",
            county=str(row["display_name"]),
            name=row["display_name"],
            url=row["portal_url"],
            enabled=bool(row["is_enabled"]),
            created_at=row["created_at"],
            last_fetch_at=_max_ts(row["last_checked_at"], row["last_success_at"]),
            last_error=row["latest_error"],
            last_new_record_at=agg["last_first"] if agg else None,
            rows_total=rows_total,
            rows_recent=rows_recent,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            now=now,
            conn=conn,
        )
        out.append(item)
    return out


def _collect_civil_filings(conn: sqlite3.Connection, now: datetime, probe: bool) -> list[SourceHealth]:
    sources = _query(
        conn,
        """
        SELECT id, source_key, display_name, adapter_type, county, source_url, is_enabled,
               last_success_at, last_error, created_at
        FROM civil_filing_sources
        ORDER BY display_name
        """,
    )
    if not sources:
        return []
    counts = {
        r["source_id"]: r
        for r in _query(
            conn,
            "SELECT source_id, COUNT(*) AS n, MAX(first_seen_at) AS last_first FROM civil_filings GROUP BY source_id",
        )
    }
    out: list[SourceHealth] = []
    for row in sources:
        agg = counts.get(row["id"])
        rows_total = int(agg["n"] or 0) if agg else 0
        metrics = _generic_metrics(
            conn,
            "civil_filings",
            "source_id",
            int(row["id"]),
            ["caption", "defendant_name"],
            now,
        )
        baseline_metrics = _generic_metrics(
            conn,
            "civil_filings",
            "source_id",
            int(row["id"]),
            ["caption", "defendant_name"],
            now,
            days=None,
        )
        rows_recent = _generic_recent_count(
            conn, "civil_filings", "source_id", int(row["id"]), now
        )
        item = _base_source(
            source_key=f"civil:{row['source_key']}",
            family="civil_filings",
            county=str(row["county"] or row["display_name"]),
            name=row["display_name"],
            url=row["source_url"],
            enabled=bool(row["is_enabled"]),
            created_at=row["created_at"],
            last_fetch_at=row["last_success_at"],
            last_error=row["last_error"],
            last_new_record_at=agg["last_first"] if agg else None,
            rows_total=rows_total,
            rows_recent=rows_recent,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            now=now,
            conn=conn,
        )
        out.append(item)
    return out


def _collect_license_sanctions(conn: sqlite3.Connection, now: datetime, probe: bool) -> list[SourceHealth]:
    sources = _query(
        conn,
        """
        SELECT id, board_key, board_name, board_url, last_fetched_at, last_status, created_at
        FROM license_sanction_sources
        ORDER BY board_name
        """,
    )
    if not sources:
        return []
    counts = {
        r["source_id"]: r
        for r in _query(
            conn,
            "SELECT source_id, COUNT(*) AS n, MAX(created_at) AS last_created FROM license_sanctions GROUP BY source_id",
        )
    }
    out: list[SourceHealth] = []
    for row in sources:
        agg = counts.get(row["id"])
        rows_total = int(agg["n"] or 0) if agg else 0
        metrics = _generic_metrics(
            conn,
            "license_sanctions",
            "source_id",
            int(row["id"]),
            ["action_taken", "description"],
            now,
        )
        baseline_metrics = _generic_metrics(
            conn,
            "license_sanctions",
            "source_id",
            int(row["id"]),
            ["action_taken", "description"],
            now,
            days=None,
        )
        rows_recent = _generic_recent_count(
            conn, "license_sanctions", "source_id", int(row["id"]), now
        )
        last_status = (row["last_status"] or "").lower()
        item = _base_source(
            source_key=f"license:{row['board_key']}",
            family="license_sanctions",
            county="Montana",
            name=row["board_name"],
            url=row["board_url"],
            enabled=True,
            created_at=row["created_at"],
            last_fetch_at=row["last_fetched_at"],
            last_error=row["last_status"] if last_status in {"failed", "error"} else None,
            last_new_record_at=agg["last_created"] if agg else None,
            rows_total=rows_total,
            rows_recent=rows_recent,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            now=now,
            conn=conn,
        )
        if item.rows_total == 0 and item.last_fetch_at and last_status == "no_records":
            # The board published successfully but returned no sanctions;
            # that is a coverage zero, not a broken parser.
            item.status = "no_data"
            item.issues = []
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# HTTP probing
# ---------------------------------------------------------------------------


def _probe_url(url: str, timeout: int = PROBE_TIMEOUT_SECONDS) -> tuple[Optional[int], Optional[str]]:
    try:
        response = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            stream=True,
            allow_redirects=True,
        )
        status = response.status_code
        response.close()
        if status in (401, 403):
            return status, "bot_blocked"
        if status == 404:
            return status, "http_404"
        if status >= 500:
            return status, f"http_{status}"
        return status, None
    except requests.exceptions.Timeout:
        return None, "timeout"
    except requests.exceptions.RequestException as exc:
        return None, f"{type(exc).__name__}: {str(exc)[:160]}"


def _carry_forward_http(conn: sqlite3.Connection, items: list[SourceHealth]) -> None:
    """Keep the last known HTTP result when a source is not probed this run."""
    previous = {
        row["source_key"]: row
        for row in _query(
            conn,
            "SELECT source_key, http_status, http_note FROM source_health_snapshots",
        )
    }
    for item in items:
        if item.http_status is not None or item.http_note:
            continue
        old = previous.get(item.source_key)
        if old is not None:
            item.http_status = old["http_status"]
            item.http_note = old["http_note"]


def _apply_probes(
    items: list[SourceHealth],
    conn: sqlite3.Connection,
    now: datetime,
    probe: bool,
) -> None:
    if not probe:
        return
    due: list[tuple[SourceHealth, float]] = []
    for item in items:
        if not item.url or not item.enabled:
            continue
        policy = POLICIES.get(item.family)
        if policy is None:
            continue
        last = _query(
            conn,
            "SELECT checked_at, http_status, http_note FROM source_health_snapshots "
            "WHERE source_key = ? ORDER BY id DESC LIMIT 1",
            (item.source_key,),
        )
        if last:
            row = last[0]
            if row["http_status"] is None and not row["http_note"]:
                pass  # no HTTP data yet -- probe it
            else:
                age = _age_hours(row["checked_at"], now)
                if age is not None and age < policy.probe_interval_hours:
                    continue
        due.append((item, policy.probe_interval_hours))

    if not due:
        return

    def probe(item: SourceHealth) -> tuple[str, Optional[int], Optional[str]]:
        status, note = _probe_url(item.url or "")
        return item.source_key, status, note

    with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, max(1, len(due)))) as pool:
        futures = [pool.submit(probe, item) for item, _ in due]
        for future in as_completed(futures):
            try:
                source_key, status, note = future.result()
            except Exception:
                continue
            for item, _interval in due:
                if item.source_key == source_key:
                    item.http_status = status
                    item.http_note = note
                    break


# ---------------------------------------------------------------------------
# Collection / persistence
# ---------------------------------------------------------------------------


def collect(conn: sqlite3.Connection, now: Optional[datetime] = None, probe: bool = True) -> list[SourceHealth]:
    now = now or _now()
    ensure_schema(conn)
    items: list[SourceHealth] = []
    items.extend(_collect_jail(conn, now, probe))
    items.extend(_collect_blotters(conn, now, probe))
    items.extend(_collect_courts(conn, now, probe))
    items.extend(_collect_code_violations(conn, now, probe))
    items.extend(_collect_civil_filings(conn, now, probe))
    items.extend(_collect_license_sanctions(conn, now, probe))
    _carry_forward_http(conn, items)
    _apply_probes(items, conn, now, probe)
    # Re-run classification after probes so HTTP failures flip ok -> degraded/failing.
    for item in items:
        if item.status in {"ok", "incomplete", "stale", "lagging", "never_run", "pending"}:
            policy = POLICIES[item.family]
            item.status = _classify(item, policy, now)
            item.issues = _completeness_issues(item, policy, now, conn)
            if item.issues and item.status in {"ok", "lagging"}:
                item.status = "incomplete"
            elif item.status == "ok" and _http_failure(item):
                item.status = "degraded"
    _apply_zero_fetch_issues(items)
    return items


def store_snapshots(conn: sqlite3.Connection, items: Iterable[SourceHealth], now: Optional[datetime] = None) -> int:
    now = now or _now()
    ensure_schema(conn)
    checked = _format_ts(now)
    count = 0
    for item in items:
        conn.execute(
            """
            INSERT INTO source_health_snapshots (
                source_key, family, county, name, source_url, enabled, status,
                last_new_record_at, last_fetch_at, created_at, last_error,
                http_status, http_note, rows_total, rows_recent,
                last_fetch_count, zero_fetch_streak,
                metrics_json, issues_json, checked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.source_key,
                item.family,
                item.county,
                item.name,
                item.url,
                1 if item.enabled else 0,
                item.status,
                item.last_new_record_at,
                item.last_fetch_at,
                item.created_at,
                item.last_error,
                item.http_status,
                item.http_note,
                item.rows_total,
                item.rows_recent,
                item.last_fetch_count,
                item.zero_fetch_streak,
                json.dumps(item.metrics, sort_keys=True),
                json.dumps(item.issues, sort_keys=True),
                checked,
            ),
        )
        count += 1
    conn.commit()
    return count


def latest_snapshots(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    try:
        return list(
            conn.execute(
                """
                SELECT s.*
                FROM source_health_snapshots s
                JOIN (SELECT source_key, MAX(id) AS max_id FROM source_health_snapshots GROUP BY source_key) x
                  ON x.max_id = s.id
                ORDER BY s.family, s.county, s.name
                """
            )
        )
    except sqlite3.Error:
        return []


def build_dashboard(conn: sqlite3.Connection) -> dict[str, Any]:
    """Latest snapshot per source plus summary counts (read-only)."""
    rows = latest_snapshots(conn)
    entries = [dict(row) for row in rows]
    now = datetime.now(timezone.utc)
    for entry in entries:
        try:
            entry["metrics"] = json.loads(entry.get("metrics_json") or "{}")
        except json.JSONDecodeError:
            entry["metrics"] = {}
        try:
            entry["issues"] = json.loads(entry.get("issues_json") or "[]")
        except json.JSONDecodeError:
            entry["issues"] = []
        for key in ("last_new_record_at", "last_fetch_at"):
            dt = _parse_ts(entry.get(key))
            age = round((now - dt).total_seconds() / 3600.0, 2) if dt else None
            entry["last_new_age_hours" if key == "last_new_record_at" else "last_fetch_age_hours"] = age

    summary = {
        "source_count": len(entries),
        "ok": sum(1 for e in entries if e["status"] == "ok"),
        "lagging": sum(1 for e in entries if e["status"] == "lagging"),
        "stale": sum(1 for e in entries if e["status"] == "stale"),
        "incomplete": sum(1 for e in entries if e["status"] == "incomplete"),
        "failing": sum(1 for e in entries if e["status"] == "failing"),
        "degraded": sum(1 for e in entries if e["status"] == "degraded"),
        "blocked": sum(1 for e in entries if e["status"] == "blocked"),
        "never_run": sum(1 for e in entries if e["status"] == "never_run"),
        "no_data": sum(1 for e in entries if e["status"] == "no_data"),
        "pending": sum(1 for e in entries if e["status"] == "pending"),
        "disabled": sum(1 for e in entries if e["status"] == "disabled"),
        "by_family": {},
    }
    for family in sorted({e["family"] for e in entries}):
        summary["by_family"][family] = sum(1 for e in entries if e["family"] == family)
    try:
        summary["open_alerts"] = conn.execute(
            "SELECT COUNT(*) FROM source_health_alerts WHERE state = 'open'"
        ).fetchone()[0]
    except sqlite3.DatabaseError:
        summary["open_alerts"] = 0
    return {"initialized": bool(entries), "summary": summary, "entries": entries}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_table(items: list[SourceHealth], limit: int = 40) -> None:
    ordered = sorted(items, key=lambda i: ({"ok": 0, "lagging": 1, "incomplete": 2, "degraded": 3,
                                          "failing": 4, "stale": 5, "never_run": 6, "no_data": 7,
                                          "blocked": 8, "disabled": 9, "pending": 10, "unknown": 11}.get(i.status, 12),
                                          i.county.lower()))
    print(f"{'STATUS':12} {'FAMILY':18} {'COUNTY':24} {'HTTP':>4} {'LAST NEW':20} {'AGE':>7} {'ROWS':>7}  NAME")
    for item in ordered[:limit]:
        age = _age_hours(item.last_new_record_at, _now())
        age_txt = f"{age:.1f}h" if age is not None else "-"
        http = str(item.http_status or "-")
        last_new = (item.last_new_record_at or "-")[:19]
        print(
            f"{item.status:12} {item.family:18} {item.county[:24]:24} {http:>4} {last_new:20} {age_txt:>7} "
            f"{item.rows_total:>7}  {item.name[:60]}"
        )
        if item.issues:
            print(f"{'':12} issues: {'; '.join(item.issues)}")
        if item.last_error:
            print(f"{'':12} error: {str(item.last_error)[:220]}")
    if len(ordered) > limit:
        print(f"... {len(ordered) - limit} more (use --json or raise --limit)")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Collect per-source freshness/completeness telemetry")
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--json", action="store_true", help="Print JSON instead of a table")
    parser.add_argument("--no-probe", action="store_true", help="Reuse cached HTTP results")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--no-store", action="store_true", help="Collect without writing snapshots")
    args = parser.parse_args(argv)

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        items = collect(conn, probe=not args.no_probe)
        if not args.no_store:
            store_snapshots(conn, items)
        if args.json:
            print(json.dumps([i.to_dict() for i in items], indent=2, default=str))
        else:
            _print_table(items, limit=args.limit)
            counts: dict[str, int] = {}
            for item in items:
                counts[item.status] = counts.get(item.status, 0) + 1
            print("\nsummary: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())