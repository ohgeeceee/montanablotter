#!/usr/bin/env python3
"""Jail roster freshness checker.

Sweeps exit 0 even when individual counties fail, so the only trustworthy
signal is jail_booking_sources.last_success_at. This checker (run hourly
from cron, after the hourly sweep) reconciles every ENABLED source:

- ACTIONABLE stale: enabled, last success >26h ago (or never), and the
  latest error does not match a known external block. Exit 1 so
  job_runner marks the run failed — something fixable-looking broke.
- KNOWN-BLOCKED stale: enabled but the source itself is the blocker
  (agency disabled public access, Zuercher inmates API 404, portal in
  maintenance mode, site unreachable/timeout). Listed, exit stays 0.
- EMPTY-OK: enabled, fresh success, but zero bookings ever. Listed as
  informational (county publishes no extractable roster, or parser gap).
- EMAIL-FED stale: sources whose only intake is an emailed roster (Hill /
  Havre DOCX). They are disabled as *web* sources, so the enabled-only loop
  above never sees them and a dead mailbox starves them silently. Reconciled
  against jail_booking_runs (run_type='email_docx') instead. Exit 1.

Read-only against the DB. Summary line printed every run; details go to
stdout for the cron log (logs/jail_freshness.log).
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timezone

DB_PATH = os.environ.get("MB_DB_PATH", "/opt/montanablotter/blotter.db")
STALE_HOURS = 26.0

# Sources with no web roster at all — the county emails a roster document and
# email_worker ingests it (run_type='email_docx'). These rows stay is_enabled=0
# so the web sweep doesn't try them, which also removes them from the loop
# above; a broken mailbox therefore went unnoticed. 30h tolerates a late send.
EMAIL_FED_SOURCES = {
    "hill": "Hill/Havre daily roster DOCX arrives by email (email_worker + havre_inmate)",
}
EMAIL_STALE_HOURS = 30.0

# Substrings (lowercased) in latest_error that mean "the source blocks us",
# not "our fetcher broke". Keep in sync with fetcher error texts.
EXTERNAL_PATTERNS = (
    "disabled by the agency",          # big-horn CitizenRIMS
    "api endpoint not found",          # carbon et al: agency never enabled public API
    "maintenance mode",                # gallatin Zuercher
    "returned html instead of json",   # gallatin Zuercher (maintenance shell)
    "site times out",                  # broadwater SKIPPED_SOURCES note
    "connection aborted",              # transient remote drops (broadwater/glacier-class)
    "max retries exceeded",            # DNS/connect failures (site down from this host)
    "temporarily unavailable",         # SourceTemporarilyUnavailable wraps
)


def _parse_dt(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except Exception:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except Exception:
            return None


def main() -> int:
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    booking_counts = {
        r["county_slug"]: r["c"]
        for r in conn.execute(
            "SELECT county_slug, COUNT(*) AS c FROM jail_bookings GROUP BY county_slug"
        )
    }
    sources = conn.execute(
        "SELECT id, county_slug, county_name, is_enabled, last_success_at, latest_error "
        "FROM jail_booking_sources ORDER BY county_name"
    ).fetchall()
    email_last_ok = {
        r["source_id"]: r["last_ok"]
        for r in conn.execute(
            "SELECT source_id, MAX(completed_at) AS last_ok FROM jail_booking_runs "
            "WHERE run_type = 'email_docx' AND status = 'success' AND fetched_count > 0 "
            "GROUP BY source_id"
        )
    }
    last_email_run = {
        r["source_id"]: r["status"]
        for r in conn.execute(
            "SELECT source_id, status FROM jail_booking_runs WHERE run_type = 'email_docx' "
            "AND id IN (SELECT MAX(id) FROM jail_booking_runs WHERE run_type = 'email_docx' "
            "GROUP BY source_id)"
        )
    }
    conn.close()

    actionable, blocked, empty_ok, fresh = [], [], [], 0
    for s in sources:
        if not s["is_enabled"]:
            continue
        slug = s["county_slug"]
        succ = _parse_dt(s["last_success_at"])
        age_h = (now - succ).total_seconds() / 3600 if succ else None
        err = (s["latest_error"] or "")
        if age_h is None or age_h > STALE_HOURS:
            entry = f"{s['county_name']} ({slug}): " + (
                f"never succeeded; error={err[:120]}"
                if age_h is None
                else f"last success {age_h:.1f}h ago ({s['last_success_at']}); error={err[:120]}"
            )
            if any(p in err.lower() for p in EXTERNAL_PATTERNS):
                blocked.append(entry)
            else:
                actionable.append(entry)
        elif booking_counts.get(slug, 0) == 0:
            empty_ok.append(
                f"{s['county_name']} ({slug}): fresh success but 0 bookings ever"
            )
        else:
            fresh += 1

    enabled_total = sum(1 for s in sources if s["is_enabled"])

    # Email-fed sources: judged on jail_booking_runs, never on last_success_at
    # (their source row is deliberately disabled for web fetching, so the loop
    # above skips them entirely).
    email_stale = []
    for s in sources:
        slug = s["county_slug"]
        if slug not in EMAIL_FED_SOURCES or s["is_enabled"]:
            continue
        last_ok_dt = _parse_dt(email_last_ok.get(s["id"]))
        age_h = (now - last_ok_dt).total_seconds() / 3600 if last_ok_dt else None
        if age_h is not None and age_h <= EMAIL_STALE_HOURS:
            continue
        last_status = last_email_run.get(s["id"]) or "no run recorded"
        detail = (
            "no successful roster ingest ever"
            if age_h is None
            else f"last roster ingested {age_h:.1f}h ago ({email_last_ok.get(s['id'])})"
        )
        email_stale.append(
            f"{s['county_name']} ({slug}) [email-fed]: {detail}; "
            f"last run status={last_status} — {EMAIL_FED_SOURCES[slug]}"
        )
    print(
        f"[{now.isoformat()}] jail freshness: enabled={enabled_total} fresh={fresh} "
        f"actionable_stale={len(actionable)} known_blocked={len(blocked)} empty_ok={len(empty_ok)} "
        f"email_fed_stale={len(email_stale)}"
    )
    for label, items in (
        ("ACTIONABLE STALE", actionable),
        ("KNOWN-BLOCKED (source-side)", blocked),
        ("EMPTY-OK (fresh, 0 bookings)", empty_ok),
        ("EMAIL-FED STALE", email_stale),
    ):
        for item in items:
            print(f"  {label}: {item}")

    return 1 if (actionable or email_stale) else 0


if __name__ == "__main__":
    sys.exit(main())
