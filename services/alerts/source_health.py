#!/usr/bin/env python3
"""
Email/admin alerts for stale, incomplete, or failing ingest sources.

Reads the latest ``source_health_snapshots`` row per source (optionally
refreshing the data-only telemetry first) and maintains ``source_health_alerts``:

* a new alert opens when a source becomes stale, incomplete, failing, or never
  ran;
* never-run sources in slow registries (civil filings, code violations, license
  boards) are collapsed into one coverage-gap alert per family once 5+ are
  affected, so a backlog of unpopulated adapters doesn't email the same list
  every 24h; the per-source rows resolve as superseded and stay in history;
* an open alert is reminded every ``source_health_alert_repeat_hours``
  (default 24h);
* it resolves automatically when the source recovers.

Usage::

    python -m services.alerts.source_health --dry-run
    python -m services.alerts.source_health --refresh
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import config
from services.alerts.legacy import collect_alert_recipients, send_plaintext_email as _send_alert_email
from services.ops.source_health import (
    POLICIES,
    SourceHealth,
    _age_hours,
    _format_ts,
    _parse_ts,
    collect,
    ensure_schema,
    latest_snapshots,
    store_snapshots,
)

ALERT_KINDS = {
    "stale": "stale",
    "incomplete": "incomplete",
    "failing": "http_error",
    "never_run": "never_run",
}

FAMILY_ORDER = {
    "jail": 0,
    "blotter": 1,
    "court": 2,
    "code_violations": 3,
    "civil_filings": 4,
    "license_sanctions": 5,
}

# Slow registries are often "added but not yet populated" (new adapters, manual
# portals). One alert per never-run source would email the same list every 24h
# forever, so collapse them into a single coverage gap per family once the count
# crosses the threshold. Per-source rows stay in the snapshot table and in
# resolved alert history.
COMPRESSED_NEVER_RUN_FAMILIES = frozenset(
    {"civil_filings", "code_violations", "license_sanctions"}
)
NEVER_RUN_GAP_MIN_SOURCES = 5
NEVER_RUN_GAP_NAME_LIMIT = 12


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _app_setting_int(conn: sqlite3.Connection, key: str, default: int) -> int:
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    except sqlite3.DatabaseError:
        return default
    if not row or row["value"] in (None, ""):
        return default
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return default


def _item_from_row(row: sqlite3.Row) -> SourceHealth:
    try:
        metrics = json.loads(row["metrics_json"] or "{}")
    except json.JSONDecodeError:
        metrics = {}
    try:
        issues = json.loads(row["issues_json"] or "[]")
    except json.JSONDecodeError:
        issues = []
    return SourceHealth(
        source_key=row["source_key"],
        family=row["family"],
        county=row["county"],
        name=row["name"],
        url=row["source_url"],
        enabled=bool(row["enabled"]),
        status=row["status"],
        last_new_record_at=row["last_new_record_at"],
        last_fetch_at=row["last_fetch_at"],
        created_at=row["created_at"],
        last_error=row["last_error"],
        http_status=row["http_status"],
        http_note=row["http_note"],
        rows_total=int(row["rows_total"] or 0),
        rows_recent=int(row["rows_recent"] or 0),
        metrics=metrics,
        issues=issues,
        snapshot_id=int(row["id"]),
        checked_at=row["checked_at"],
    )


def _active_alerts(items: list[SourceHealth]) -> dict[tuple[str, str], dict[str, Any]]:
    active: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        if not item.enabled or item.status == "blocked":
            continue
        kind = ALERT_KINDS.get(item.status)
        if not kind:
            continue
        age = _age_hours(item.last_new_record_at, datetime.now(timezone.utc))
        summary_bits = [f"{item.name} is {item.status}"]
        if item.last_new_record_at:
            summary_bits.append(f"last new record {item.last_new_record_at}")
            if age is not None:
                summary_bits.append(f"({age:.1f}h ago)")
        else:
            summary_bits.append("no new records ever")
        # HTTP context matters for staleness/failures; for completeness-only
        # alerts a blocked probe is noise (the feed may be delivered another way).
        if item.status in {"stale", "failing", "never_run"} or (
            item.http_status is not None and item.http_status >= 500
        ):
            if item.http_status is not None:
                summary_bits.append(f"HTTP {item.http_status}")
            elif item.http_note:
                summary_bits.append(item.http_note[:240])
        if item.issues:
            summary_bits.append("; ".join(item.issues))
        if item.last_error:
            summary_bits.append(f"error: {str(item.last_error)[:300]}")

        active[(item.source_key, kind)] = {
            "source_key": item.source_key,
            "family": item.family,
            "county": item.county,
            "name": item.name,
            "url": item.url,
            "alert_kind": kind,
            "status": item.status,
            "summary": " — ".join(summary_bits),
            "last_new_record_at": item.last_new_record_at,
            "last_fetch_at": item.last_fetch_at,
            "http_status": item.http_status,
            "http_note": item.http_note,
            "rows_total": item.rows_total,
            "rows_recent": item.rows_recent,
            "metrics": item.metrics,
            "issues": item.issues,
            "last_error": item.last_error,
        }
    return active


def _coverage_gap_alerts(
    active: dict[tuple[str, str], dict[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Build one coverage-gap alert per family with many never-run sources."""
    by_family: dict[str, list[dict[str, Any]]] = {}
    for alert in active.values():
        if alert["alert_kind"] != "never_run":
            continue
        if alert["family"] not in COMPRESSED_NEVER_RUN_FAMILIES:
            continue
        by_family.setdefault(alert["family"], []).append(alert)

    gaps: dict[tuple[str, str], dict[str, Any]] = {}
    for family, entries in by_family.items():
        if len(entries) < NEVER_RUN_GAP_MIN_SOURCES:
            continue
        entries = sorted(entries, key=lambda a: (a["county"] or a["name"]).lower())
        shown = ", ".join((a["county"] or a["name"]) for a in entries[:NEVER_RUN_GAP_NAME_LIMIT])
        if len(entries) > NEVER_RUN_GAP_NAME_LIMIT:
            shown += f" … +{len(entries) - NEVER_RUN_GAP_NAME_LIMIT} more"
        gaps[(f"{family}:coverage-gap", "coverage_gap")] = {
            "source_key": f"{family}:coverage-gap",
            "family": family,
            "county": "",
            "name": f"{len(entries)} {family.replace('_', ' ')} sources have never produced a row",
            "url": "",
            "alert_kind": "coverage_gap",
            "status": "never_run",
            "summary": f"{len(entries)} sources have never produced a row (coverage gap): {shown}",
            "last_new_record_at": None,
            "last_fetch_at": None,
            "http_status": None,
            "http_note": None,
            "rows_total": sum(int(a.get("rows_total") or 0) for a in entries),
            "rows_recent": 0,
            "metrics": {},
            "issues": [],
            "last_error": None,
        }
    return gaps


def _open_rows(conn: sqlite3.Connection) -> dict[tuple[str, str], sqlite3.Row]:
    rows = conn.execute(
        "SELECT * FROM source_health_alerts WHERE state = 'open' ORDER BY id DESC"
    ).fetchall()
    out: dict[tuple[str, str], sqlite3.Row] = {}
    for row in rows:
        key = (row["source_key"], row["alert_kind"])
        out.setdefault(key, row)
    return out


def _format_active(alerts: list[dict[str, Any]], heading: str) -> str:
    lines = [heading, "", f"Admin page: {config.BASE_URL.rstrip('/')}/admin/operations/source-health", ""]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for alert in alerts:
        grouped.setdefault(alert["family"], []).append(alert)
    # Coverage gaps in the slower-moving registries are summarised rather than
    # listed one-per-line; the alert table and admin page still have every row.
    compressed_families = {"civil_filings", "code_violations", "license_sanctions"}
    for family in sorted(grouped, key=lambda f: (FAMILY_ORDER.get(f, 99), f)):
        entries = grouped[family]
        lines.append(f"[{family.replace('_', ' ').upper()}]")
        if family in compressed_families:
            never = [a for a in entries if a["alert_kind"] == "never_run"]
            others = [a for a in entries if a["alert_kind"] != "never_run"]
            if never:
                names = ", ".join((a["county"] or a["name"]) for a in never[:20])
                if len(never) > 20:
                    names += f" … +{len(never) - 20} more"
                lines.append(f"- {len(never)} sources have never produced a row (coverage gap): {names}")
                lines.append("")
            entries = others
        for alert in entries:
            lines.extend([
                f"- {alert['name']} [{alert['alert_kind']}]  ({alert['source_key']})",
                f"  County/scope: {alert['county']}",
                f"  Summary: {alert['summary']}",
                f"  Last new record: {alert['last_new_record_at'] or 'never'}",
                f"  Last fetch: {alert['last_fetch_at'] or 'never'}",
                f"  HTTP: {alert['http_status'] or 'unknown'} {alert['http_note'] or ''}".rstrip(),
                f"  Rows: {alert['rows_total']} total / {alert['rows_recent']} recent",
            ])
            if alert["issues"]:
                lines.append(f"  Completeness: {'; '.join(alert['issues'])}")
            if alert["last_error"]:
                lines.append(f"  Error: {str(alert['last_error'])[:500]}")
            if alert["url"]:
                lines.append(f"  URL: {alert['url']}")
            lines.append("")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _format_resolved(rows: list[sqlite3.Row]) -> str:
    lines = [
        "The following source-health alerts resolved:",
        "",
        f"Admin page: {config.BASE_URL.rstrip('/')}/admin/operations/source-health",
        "",
    ]
    for row in rows:
        lines.append(f"- {row['name']} [{row['alert_kind']}] ({row['source_key']})")
        lines.append(f"  Previous summary: {row['summary'] or 'n/a'}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def run(*, refresh: bool = True, dry_run: bool = False, force_reminder: bool = False) -> int:
    conn = _connect()
    ensure_schema(conn)
    now = datetime.now(timezone.utc)

    if refresh and not dry_run:
        items = collect(conn, probe=False)
        store_snapshots(conn, items, now)
    else:
        items = [_item_from_row(row) for row in latest_snapshots(conn)]

    active = _active_alerts(items)
    gaps = _coverage_gap_alerts(active)
    suppressed_summary = {
        key: gaps[(f"{alert['family']}:coverage-gap", "coverage_gap")]["summary"]
        for key, alert in active.items()
        if alert["alert_kind"] == "never_run"
        and alert["family"] in {gap["family"] for gap in gaps.values()}
    }
    if suppressed_summary:
        # Drop the per-source rows; they resolve below and the gap alert replaces them.
        active = {key: alert for key, alert in active.items() if key not in suppressed_summary}
        active.update(gaps)
    open_rows = _open_rows(conn)
    repeat_hours = max(
        1,
        _app_setting_int(
            conn,
            "source_health_alert_repeat_hours",
            24,
        ),
    )
    repeat_after = timedelta(hours=repeat_hours)

    new_alerts: list[dict[str, Any]] = []
    reminder_alerts: list[dict[str, Any]] = []
    resolved_alerts: list[sqlite3.Row] = []

    for key, alert in active.items():
        row = open_rows.get(key)
        if row is None:
            new_alerts.append(alert)
            if not dry_run:
                conn.execute(
                    """
                    INSERT INTO source_health_alerts (
                        source_key, alert_kind, state, summary, name, county,
                        first_detected_at, last_detected_at, updated_at
                    ) VALUES (?, ?, 'open', ?, ?, ?, datetime('now'), datetime('now'), datetime('now'))
                    """,
                    (
                        alert["source_key"],
                        alert["alert_kind"],
                        alert["summary"],
                        alert["name"],
                        alert["county"],
                    ),
                )
            continue

        if not dry_run:
            conn.execute(
                """
                UPDATE source_health_alerts
                SET summary = ?, name = ?, county = ?,
                    last_detected_at = datetime('now'), updated_at = datetime('now')
                WHERE id = ?
                """,
                (alert["summary"], alert["name"], alert["county"], row["id"]),
            )

        last_sent = _parse_timestamp(row["last_sent_at"])
        if force_reminder or last_sent is None or (now - last_sent) >= repeat_after:
            reminder_alerts.append(alert)

    consolidated = 0
    for key, row in open_rows.items():
        if key in active:
            continue
        if key in suppressed_summary:
            # Replaced by a coverage-gap alert; keep the row as resolved history
            # but don't email a 56-line resolution notice.
            consolidated += 1
            if not dry_run:
                conn.execute(
                    """
                    UPDATE source_health_alerts
                    SET state = 'resolved', resolved_at = datetime('now'), updated_at = datetime('now'),
                        summary = ?
                    WHERE id = ?
                    """,
                    (f"Superseded by coverage gap: {suppressed_summary[key]}", row["id"]),
                )
            continue
        resolved_alerts.append(row)
        if not dry_run:
            conn.execute(
                """
                UPDATE source_health_alerts
                SET state = 'resolved', resolved_at = datetime('now'), updated_at = datetime('now')
                WHERE id = ?
                """,
                (row["id"],),
            )

    recipients = collect_alert_recipients(conn)
    sent_active = False
    sent_resolved = False

    if new_alerts or reminder_alerts:
        body_parts = []
        if new_alerts:
            body_parts.append(_format_active(new_alerts, "New source-health alerts:"))
        if reminder_alerts:
            body_parts.append(_format_active(reminder_alerts, "Ongoing source-health alerts still active:"))
        if consolidated:
            body_parts.append(
                f"Consolidated {consolidated} per-source never-run alert(s) into coverage-gap alerts; "
                "per-source history is kept as resolved alerts."
            )
        subject = (
            f"[Montana Blotter] Source health: {len(new_alerts) + len(reminder_alerts)} alert(s)"
        )
        if dry_run:
            sent_active = True
        else:
            sent_active = _send_alert_email(recipients, subject, "\n".join(body_parts))
        if sent_active and not dry_run:
            for alert in [*new_alerts, *reminder_alerts]:
                conn.execute(
                    """
                    UPDATE source_health_alerts
                    SET last_sent_at = datetime('now'), updated_at = datetime('now')
                    WHERE source_key = ? AND alert_kind = ? AND state = 'open'
                    """,
                    (alert["source_key"], alert["alert_kind"]),
                )

    if resolved_alerts:
        subject = f"[Montana Blotter] Source health recovered: {len(resolved_alerts)} source(s)"
        if dry_run:
            sent_resolved = True
        else:
            sent_resolved = _send_alert_email(recipients, subject, _format_resolved(resolved_alerts))

    conn.commit()
    conn.close()

    print(
        f"recipients={len(recipients)} new={len(new_alerts)} "
        f"reminders={len(reminder_alerts)} resolved={len(resolved_alerts)} "
        f"consolidated={consolidated} "
        f"sent_active={int(sent_active)} sent_resolved={int(sent_resolved)}"
    )
    return 0


def _parse_timestamp(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Alert on stale/incomplete/failing ingest sources.")
    parser.add_argument("--db", default=config.DB_PATH, help="Path to blotter.db")
    parser.add_argument("--no-refresh", action="store_true", help="Use stored snapshots instead of re-reading source tables")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without sending email or writing alert state")
    parser.add_argument("--force-reminder", action="store_true", help="Remind on every open alert regardless of repeat interval")
    args = parser.parse_args()

    if args.db != config.DB_PATH:
        # The module reads config.DB_PATH in _connect; keep tests/ad-hoc use simple.
        import services.alerts.source_health as self_module

        original = self_module._connect

        def _connect_custom() -> sqlite3.Connection:
            conn = sqlite3.connect(args.db, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 30000")
            return conn

        self_module._connect = _connect_custom

    return run(refresh=not args.no_refresh, dry_run=args.dry_run, force_reminder=args.force_reminder)


if __name__ == "__main__":
    raise SystemExit(main())