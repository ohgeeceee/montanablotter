"""
daily_planner.py — Autonomous daily task generator for the Montana Blotter agent fleet.

Runs at 06:45 MT each morning (before the 07:00 digest). Queries the DB and logs
to compute the current state of the pipeline, then writes prioritized work items
to agent-queue/ for each agent profile. No LLM calls — pure stdlib + sqlite3.

Each agent checks their queue directory at the start of each session and works through
outstanding items. This is what makes the fleet autonomous: they always have a concrete,
data-driven work list even without Jon prompting them.

Cron (add to crontab.txt):
  45 13 * * * MB_DB_PATH=/opt/montanablotter/blotter.db \
      /usr/bin/flock -n /tmp/daily-planner.lock \
      /opt/montanablotter/venv/bin/python3 /opt/montanablotter/job_runner.py \
      --name daily_planner --log /opt/montanablotter/logs/daily_planner.log \
      --workdir /opt/montanablotter -- \
      /opt/montanablotter/venv/bin/python3 -m services.agents.daily_planner
"""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import config

QUEUE_ROOT = Path(os.getenv("AGENT_QUEUE", "/opt/montanablotter/agent-queue"))
DB_PATH = Path(os.getenv("MB_DB_PATH", "/opt/montanablotter/blotter.db"))
LOGS_DIR = Path(os.getenv("MB_LOGS_DIR", "/opt/montanablotter/logs"))
UPLOADS_DIR = Path(os.getenv("MB_UPLOADS_DIR", "/opt/montanablotter/uploads"))

# The county population is derived at runtime from the ingest tables (see
# _county_ingest_gaps). The old hardcoded ACTIVE_COUNTIES set was stale in both
# directions: blotters only holds 7 counties (incident reports arrive by email
# for a subset), while the jail-roster registry has 32 enabled sources plus
# Hill's email DOCX ingest, whose source row is disabled. A static list would
# either invent gaps for counties with fresh roster data or hide counties that
# have no adapter at all.

GAP_WARN_HOURS = 72
GAP_CRITICAL_HOURS = 120
STUCK_PDF_HOURS = 6

# Sources the publishing agency has disabled at the source. They stay enabled
# in jail_booking_sources (the row is the only record of the source and can be
# re-enabled if the agency later publishes a public roster) and the hourly
# sweep skips them via SKIPPED_SOURCES, but they are known, accepted outages.
# They must never read as a new failure and must not generate outreach emails.
POLICY_BLOCKED_SOURCES = {
    "big-horn": "agency disabled public inmate access (CitizenRIMS inmatesEnabled=false)",
}


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso_now() -> str:
    return _utcnow().strftime("%Y-%m-%dT%H:%M:%S")


def _stamp() -> str:
    # Date-only so the idempotency key is stable within a day.
    # Using YYYYMMDD_HHMM caused a new unique key every minute, letting
    # each cron run pile up a separate kanban task forever.
    return _utcnow().strftime("%Y%m%d")


def _archive_old_items(max_age_days: int = 2) -> None:
    """Move agent-queue .md files older than max_age_days to archive/ subdirs."""
    cutoff = _utcnow() - timedelta(days=max_age_days)
    for profile_dir in QUEUE_ROOT.iterdir():
        if not profile_dir.is_dir() or profile_dir.name.startswith(
            ("_", "archive", "digests", "bin", "new-counties", "red-tier")
        ):
            continue
        archive_dir = profile_dir / "archive"
        for md in profile_dir.glob("*.md"):
            try:
                mtime = datetime.fromtimestamp(md.stat().st_mtime, tz=UTC)
                if mtime < cutoff:
                    archive_dir.mkdir(exist_ok=True)
                    md.rename(archive_dir / md.name)
            except Exception:
                pass


def _write_item(
    profile: str,
    slug: str,
    tier: str,
    status: str,
    priority: str,
    body: str,
    related_county: str = "",
) -> Path:
    """Write a single work item .md file to the profile's queue directory.

    Skips writing if today's file for this slug already exists — prevents
    duplicate kanban tasks when the planner re-runs (e.g. after a crash).
    """
    queue_dir = QUEUE_ROOT / profile
    queue_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{_stamp()}-{slug}.md"
    item = queue_dir / filename
    if item.exists():
        return item  # already written today — don't create a second task
    frontmatter = textwrap.dedent(f"""\
        ---
        profile: {profile}
        created: {_iso_now()}
        tier: {tier}
        status: {status}
        priority: {priority}
        related_county: "{related_county}"
        related_files: []
        ---

    """)
    item.write_text(frontmatter + body.strip() + "\n", encoding="utf-8")
    return item


def _open_db() -> sqlite3.Connection | None:
    if not DB_PATH.exists():
        return None
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    except Exception:
        return None


def _open_page_views() -> sqlite3.Connection | None:
    """Open the local-only page_views.db for read-only analytics queries.

    Returns None if the DB doesn't exist yet (first run, or before any
    request has been served). Callers should treat that as "no data"
    rather than an error.
    """
    try:
        from db import _PAGE_VIEWS_DB_PATH
    except Exception:
        return None
    import os
    if not os.path.exists(_PAGE_VIEWS_DB_PATH):
        return None
    try:
        conn = sqlite3.connect(str(_PAGE_VIEWS_DB_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


# ── Data-collection helpers ──────────────────────────────────────────────────

def _parse_db_ts(value: object) -> datetime | None:
    """Parse a timestamp written by the ingestion code.

    Writers store SQLite ``datetime('now')`` (``YYYY-MM-DD HH:MM:SS``) or
    ISO-8601 with a ``T`` separator and sometimes an offset. Naive values are
    treated as UTC, matching the rest of the planner.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw.replace(" ", "T"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names for a table (names come from internal constants)."""
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _fetch_rows(conn: sqlite3.Connection, sql: str) -> list[sqlite3.Row]:
    """Run a query, treating a missing table as an absent feed.

    A missing table means this database has no such feed (e.g. a minimal
    synthetic DB with only ``blotters``), not that the query is wrong. Missing
    optional columns are handled by the caller; a missing required column raises
    so it cannot turn into another silent "all healthy" result.
    """
    try:
        return conn.execute(sql).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise


def _row_get(row: sqlite3.Row, key: str, default: object = None) -> object:
    """Row lookup that tolerates optional columns not present in the SELECT."""
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _county_key(value: object) -> str:
    """Normalize a county name or slug so 'Silver Bow' and 'silver-bow' match."""
    text = str(value or "").strip().lower()
    return "-".join(part for part in re.split(r"[^a-z0-9]+", text) if part)


def _county_ingest_gaps(conn: sqlite3.Connection) -> list[dict]:
    """Return one entry per county with an active ingest adapter, stalest first.

    Silence means the county's most recent successful ingest across its
    jail-roster and incident-blotter feeds is old (or never happened). The
    population comes from the data, not from a hardcoded county list:
    ``blotters`` only holds the 7 counties that send incident reports by email,
    while the jail-roster registry has 32 enabled sources plus Hill's email
    DOCX ingest (whose source row is disabled). A blotters-only query would
    either miss most counties or invent 9999h gaps for counties that are
    current through their roster feed.

    Each entry is ``{county, slug, hours, last_at, source, reason,
    policy_blocked}``. ``hours`` is 9999.0 and ``reason`` is set when a county
    has an adapter but no successful ingest at all. ``policy_blocked`` marks
    sources the agency has disabled at the source; they stay visible but are
    not actionable gaps or outreach targets. If the database has no readable
    ingest source, one explicit "(schema)" gap is returned instead of [].
    """
    now = _utcnow()
    states: dict[str, dict] = {}
    display_names: dict[str, str] = {}

    def note(county_key: object, last_at: object, source: str, name: str | None = None,
             reason: str = "") -> None:
        key = _county_key(county_key)
        if not key:
            return
        entry = states.setdefault(
            key,
            {
                "last_at": None,
                "source": "",
                "reason": None,
                "name": name or key,
                "name_is_key": name is None,
            },
        )
        when = _parse_db_ts(last_at)
        if name is not None:
            entry["name"] = name
            entry["name_is_key"] = False
        if when is not None and (entry["last_at"] is None or when > entry["last_at"]):
            entry["last_at"] = when
            entry["source"] = source
            entry["reason"] = None
        elif entry["last_at"] is None and reason:
            entry["reason"] = reason

    # Display names come from the registry when it has them; the slug is the
    # fallback (e.g. Hill's email ingest has a disabled registry row).
    source_columns = _table_columns(conn, "jail_booking_sources")
    if source_columns and "county_name" in source_columns:
        for row in _fetch_rows(
            conn,
            "SELECT LOWER(county_slug) AS county, county_name FROM jail_booking_sources",
        ):
            display_names[_county_key(row["county"])] = row["county_name"]

    # 1. Enabled jail-roster adapters. last_success_at is set by the jail runner
    #    when a fetch succeeds, even when the roster contains 0 inmates.
    if source_columns:
        if "last_success_at" not in source_columns:
            raise RuntimeError(
                "jail_booking_sources.last_success_at is missing; cannot assess "
                "county ingest freshness"
            )
        selects = ["LOWER(county_slug) AS county", "MAX(last_success_at) AS last_at"]
        if "latest_error" in source_columns:
            selects.append("MAX(latest_error) AS last_error")
        if "county_name" in source_columns:
            selects.append("MAX(county_name) AS county_name")
        for row in _fetch_rows(
            conn,
            "SELECT " + ", ".join(selects)
            + " FROM jail_booking_sources WHERE is_enabled = 1 "
            "GROUP BY LOWER(county_slug)",
        ):
            reason = "enabled but never succeeded"
            error = _row_get(row, "last_error")
            if error:
                reason += f": {error}"
            note(
                row["county"],
                row["last_at"],
                "roster",
                _row_get(row, "county_name"),
                reason,
            )

    # 2. Bookings prove the last successful parse even when the source row was
    #    not updated (Hill's email ingest is disabled in the registry but live).
    booking_columns = _table_columns(conn, "jail_bookings")
    if "last_seen_at" in booking_columns:
        for row in _fetch_rows(
            conn,
            "SELECT LOWER(county_slug) AS county, MAX(last_seen_at) AS last_at "
            "FROM jail_bookings GROUP BY LOWER(county_slug)",
        ):
            note(row["county"], row["last_at"], "roster")

    # 3. Incident blotters. upload_date is the ingest timestamp; created_at is
    #    only a fallback for older schemas (the production table has no
    #    created_at column, which is what made the old query silently fail).
    blotter_columns = _table_columns(conn, "blotters")
    if "upload_date" in blotter_columns:
        blotter_sql = (
            "SELECT LOWER(county) AS county, county AS county_name, "
            "MAX(upload_date) AS last_at FROM blotters GROUP BY LOWER(county)"
        )
    elif "created_at" in blotter_columns:
        blotter_sql = (
            "SELECT LOWER(county) AS county, county AS county_name, "
            "MAX(created_at) AS last_at FROM blotters GROUP BY LOWER(county)"
        )
    else:
        blotter_sql = None
    if blotter_sql:
        for row in _fetch_rows(conn, blotter_sql):
            note(row["county"], row["last_at"], "blotter", row["county_name"])

    # Classify publisher-disabled sources as known policy blocks. They stay in
    # the population (the row is the only record and may become viable), but
    # report generators must keep them out of the actionable gap/outreach lists.
    for county, entry in states.items():
        if entry["last_at"] is None and county in POLICY_BLOCKED_SOURCES:
            entry["policy_blocked"] = True
            entry["reason"] = f"policy-blocked: {POLICY_BLOCKED_SOURCES[county]}"

    if not states:
        return [{
            "county": "(schema)",
            "hours": 9999.0,
            "last_at": None,
            "source": "none",
            "reason": "no ingest data available (blotters / jail_booking_sources / "
            "jail_bookings missing or empty)",
        }]

    gaps = []
    for county, entry in states.items():
        if entry["name_is_key"]:
            display = display_names.get(county) or county.replace("-", " ").title()
        else:
            display = entry["name"]
        if entry["last_at"] is None:
            gaps.append({
                "county": display,
                "slug": county,
                "hours": 9999.0,
                "last_at": None,
                "source": "none",
                "reason": entry["reason"] or "no successful ingest",
                "policy_blocked": bool(entry.get("policy_blocked")),
            })
            continue
        gaps.append({
            "county": display,
            "slug": county,
            "hours": round((now - entry["last_at"]).total_seconds() / 3600, 1),
            "last_at": entry["last_at"].strftime("%Y-%m-%d %H:%M:%S"),
            "source": entry["source"],
            "reason": None,
            "policy_blocked": bool(entry.get("policy_blocked")),
        })
    gaps.sort(key=lambda gap: gap["hours"], reverse=True)
    return gaps


def _shorten(text: object, limit: int = 200) -> str:
    """Collapse whitespace and truncate long stored errors for report lines."""
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def _gap_suffix(gap: dict) -> str:
    """Append the reason when a gap is not just an old timestamp."""
    reason = gap.get("reason")
    return f" — {_shorten(reason)}" if reason else ""


def _gap_line(gap: dict) -> str:
    """One report line for a county gap, whether or not it has a timestamp."""
    if gap["hours"] >= 9999:
        return f"{gap['county']}: no successful ingest{_gap_suffix(gap)}"
    return f"{gap['county']}: {gap['hours']:.0f}h since last ingest{_gap_suffix(gap)}"


def _stuck_pdfs() -> list[dict]:
    """Return PDFs in uploads/ older than STUCK_PDF_HOURS hours."""
    stuck = []
    if not UPLOADS_DIR.exists():
        return stuck
    cutoff = _utcnow() - timedelta(hours=STUCK_PDF_HOURS)
    try:
        for pdf in UPLOADS_DIR.glob("*.pdf"):
            mtime = datetime.fromtimestamp(pdf.stat().st_mtime, tz=UTC)
            if mtime < cutoff:
                age_h = round((_utcnow() - mtime).total_seconds() / 3600, 1)
                stuck.append({"path": str(pdf), "name": pdf.name, "age_h": age_h})
    except Exception:
        pass
    stuck.sort(key=lambda x: x["age_h"], reverse=True)
    return stuck


_ERROR_RE = re.compile(r"error|fail|exception", re.IGNORECASE)
# Summary lines that report a zero count are not failures ("Errors: 0",
# "failed=0", "sync_failures=0"). Without this, the health check flagged
# every successful run whose summary happened to mention those words.
_ZERO_COUNTER_RE = re.compile(
    r"[\"']?(?:errors?|failed|failures|sync_failures|error_count)[\"']?\s*[=:]\s*0\b",
    re.IGNORECASE,
)
_FATAL_MARKER_RE = re.compile(
    r"\b(?:Traceback|RuntimeError|HTTPError|Error|Exception)\b", re.IGNORECASE
)


def _is_error_line(line: str) -> bool:
    """True when a line reports a real error rather than a zero-count summary."""
    if _ZERO_COUNTER_RE.search(line):
        # A genuine failure marker elsewhere on the line still counts.
        return bool(_FATAL_MARKER_RE.search(line))
    return bool(_ERROR_RE.search(line))


_JOB_START_RE = re.compile(
    r"\[(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\]]*)\]\s*"
    r"job_start status=(?P<status>\S+)"
)
_JOB_FINISH_RE = re.compile(
    r"\[(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\]]*)\]\s*"
    r"job_finish status=(?P<status>\S+)"
)


def _parse_log_ts(line: str) -> datetime | None:
    """Parse a log line's timestamp (job_runner bracket or fetcher space format)."""
    match = re.search(
        r"\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\]",
        line,
    )
    if match:
        raw = match.group(1)
    else:
        match = re.search(
            r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[,.]\d+)?", line
        )
        if not match:
            return None
        raw = f"{match.group(1)}T{match.group(2)}"
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (ts if ts.tzinfo else ts.replace(tzinfo=UTC)).astimezone(UTC)


def _log_error_lines(
    log_name: str, hours: int = 24, after: datetime | None = None
) -> list[str]:
    """Return error-looking log lines from the last N hours (optionally after `after`)."""
    log = LOGS_DIR / f"{log_name}.log"
    if not log.exists():
        return []
    cutoff = _utcnow() - timedelta(hours=hours)
    errors: list[str] = []
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-3000:]
        for line in lines:
            if not _is_error_line(line):
                continue
            ts = _parse_log_ts(line)
            if ts is not None:
                if ts < cutoff:
                    continue
                if after is not None and ts < after:
                    continue
            errors.append(line[:220])
    except OSError:
        pass
    return errors[-20:]


def _log_tail_errors(log_name: str, hours: int = 24) -> list[str]:
    """Tail a log file and return lines matching ERROR/FAIL/EXCEPTION from the last N hours."""
    return _log_error_lines(log_name, hours)


def _last_run(log_path: Path) -> dict | None:
    """Describe the most recent job_start/job_finish pair in a log.

    Returns ``{"start_ts", "finish_ts", "status", "errors"}``. When the latest
    job_start has no matching job_finish (crashed/killed), status is
    ``"no-finish"`` and ``errors`` covers the trailing segment.
    """
    try:
        lines = log_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()[-20000:]
    except OSError:
        return None

    starts = [
        (i, _parse_log_ts(line), m.group("status"))
        for i, line in enumerate(lines)
        if (m := _JOB_START_RE.search(line))
    ]
    finishes = [
        (i, _parse_log_ts(line), m.group("status"))
        for i, line in enumerate(lines)
        if (m := _JOB_FINISH_RE.search(line))
    ]
    if not starts and not finishes:
        return None

    last_finish_i, last_finish_ts, last_status = finishes[-1] if finishes else (None, None, None)
    last_start_i, last_start_ts, _ = starts[-1] if starts else (None, None, None)

    if last_finish_i is None or (last_start_i is not None and last_start_i > last_finish_i):
        # A run started but never reported a finish (crashed or killed).
        start_i = last_start_i if last_start_i is not None else 0
        segment = lines[start_i:]
        return {
            "start_ts": last_start_ts,
            "finish_ts": None,
            "status": "no-finish",
            "errors": [line[:220] for line in segment if _is_error_line(line)],
        }

    start_i = max([i for i, _, _ in starts if i < last_finish_i], default=0)
    segment = lines[start_i:last_finish_i + 1]
    return {
        "start_ts": next((ts for i, ts, _ in starts if i == start_i), None),
        "finish_ts": last_finish_ts,
        "status": last_status,
        "errors": [line[:220] for line in segment if _is_error_line(line)],
    }


def _fmt_ts(ts: datetime | None) -> str:
    return ts.isoformat(timespec="seconds") if ts else "unknown"


def _live_crontab_text() -> str:
    """Return the live crontab, falling back to the checked-in schedule file."""
    try:
        proc = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout
    except Exception:
        pass
    try:
        return Path("/opt/montanablotter/crontab.txt").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return ""


def _cron_schedules_job(log_name: str, aliases: tuple[str, ...] = ()) -> bool:
    """True when a crontab entry runs *log_name* or one of its aliases.

    Cron job names don't always match the log stem (the jail sweep logs to
    jail_booking_ingest.log under --name jail_booking_ingest_hourly), so
    callers pass the aliases they accept.
    """
    names = (log_name,) + tuple(aliases)
    text = _live_crontab_text()
    return any(re.search(rf"--name\s+{re.escape(name)}\b", text) for name in names)


def _last_run_timestamp(log_path: Path) -> str | None:
    """Last successful job_finish timestamp in a log, else the file mtime."""
    if not log_path.exists():
        return None
    last_ok = None
    try:
        lines = log_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()[-3000:]
    except OSError:
        return None
    for line in lines:
        match = re.search(
            r"\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\]]*)\]\s*"
            r"job_finish status=(\S+)",
            line,
        )
        if match and match.group(2) == "ok":
            last_ok = match.group(1)
    if last_ok:
        return last_ok
    try:
        return datetime.fromtimestamp(log_path.stat().st_mtime, tz=UTC).isoformat(
            timespec="seconds"
        )
    except OSError:
        return None


def _scraper_status(
    log_name: str,
    cron_aliases: tuple[str, ...],
    label: str,
    expected: str,
) -> tuple[str, bool]:
    """Build one health-check line. Returns (line, is_problem).

    A missing log is never reported as healthy: it means the job never ran
    (or has no schedule), which is exactly the false green the old
    "no errors in the log" check produced. The latest job_start/job_finish
    pair is authoritative for whether the most recent run succeeded, and
    errors are counted inside that run instead of over an arbitrary window,
    so a fixed earlier failure cannot keep a healthy scraper red forever.
    """
    log_path = LOGS_DIR / f"{log_name}.log"
    scheduled = _cron_schedules_job(log_name, cron_aliases)

    if not log_path.exists():
        if scheduled:
            return (
                f"- ⚠  no log yet: {label} (expect every {expected}; cron entry "
                f"present but no {log_path.name} has been written)",
                True,
            )
        return (
            f"- ⚠  no schedule / never run: {label} (expect every {expected}; "
            f"no cron entry and no {log_path.name})",
            True,
        )

    run = _last_run(log_path)
    if run is None:
        errors = _log_error_lines(log_name, 26)
        if errors:
            return (
                f"- ⚠️  {label} (expect every {expected}): {len(errors)} error(s) "
                f"in the last 26h (no job_start/job_finish marker)",
                True,
            )
        return (
            f"- ⚠️  {label} (expect every {expected}): log exists but no "
            f"job_start/job_finish marker — never run through the job runner",
            True,
        )

    finish_ts = _fmt_ts(run["finish_ts"] or run["start_ts"])
    if run["status"] != "ok":
        return (
            f"- ⚠️  {label} (expect every {expected}): last run {finish_ts} "
            f"did not finish OK; {len(run['errors'])} error(s) in that run",
            True,
        )
    if run["errors"]:
        return (
            f"- ⚠️  {label} (expect every {expected}): {len(run['errors'])} "
            f"error(s) during the last run ({finish_ts})",
            True,
        )
    return (
        f"- ✓  {label} (expect every {expected}); last run {finish_ts}",
        False,
    )


def _jail_roster_stale(conn: sqlite3.Connection, threshold_h: float = 4.0) -> list[dict]:
    """Return jail_bookings counties not updated within threshold_h hours."""
    stale: list[dict] = []
    try:
        rows = conn.execute(
            "SELECT LOWER(county) AS county, MAX(last_seen_at) AS last_seen "
            "FROM jail_bookings GROUP BY LOWER(county)"
        ).fetchall()
    except Exception:
        return stale
    now = _utcnow()
    for row in rows:
        try:
            raw = str(row["last_seen"]).replace(" ", "T")
            last = datetime.fromisoformat(raw)
            if last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            gap_h = round((now - last).total_seconds() / 3600, 1)
            if gap_h > threshold_h:
                stale.append({"county": str(row["county"]), "hours": gap_h})
        except Exception:
            continue
    stale.sort(key=lambda x: x["hours"], reverse=True)
    return stale


def _post_audit_backlog(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM posts "
            "WHERE audit_status IS NULL OR audit_status = 'pending'"
        ).fetchone()
        return int(row["n"]) if row else 0
    except Exception:
        return 0


# ── Per-profile task generators ──────────────────────────────────────────────

def _generate_ops_tasks(conn: sqlite3.Connection | None) -> None:
    gunicorn_errors = _log_tail_errors("gunicorn", 24)
    backup_errors = _log_tail_errors("backup", 48)

    lines = [
        "# Daily Ops Health Check",
        "",
        "## Required actions",
        "",
        "1. Probe mtblotter.com — verify HTTP 200, response time <2s.",
        "2. Check all systemd units:",
        "   `systemctl is-active montanablotter nginx fb-page-manager blog-dup-checker`",
        "3. Disk usage: `df -h / /root` — alert if >80%.",
        "4. TLS cert: check expiry with openssl — alert if <21 days.",
        "5. Backup chain: verify 7 daily .bak files exist in db_backups/.",
        "   If latest is missing or >24h stale, trigger Yellow-tier snapshot.",
        "",
        "## Known issues",
        "",
        "- SSH brute-force sustained elevation (~11k/day) — check fail2ban counts.",
        "- Court calendar WAF block (pubcourts.mt.gov) since 2026-05-17 — note if recovered.",
        "",
    ]

    if gunicorn_errors:
        lines += [f"## Gunicorn errors (last 24h) — investigate", ""]
        for e in gunicorn_errors[:5]:
            lines.append(f"- `{e.strip()}`")
        lines.append("")

    if backup_errors:
        lines += ["## Backup log anomalies", ""]
        for e in backup_errors[:3]:
            lines.append(f"- `{e.strip()}`")
        lines.append("")

    _write_item("ops", "daily-ops-check", "green", "open", "high",
                "\n".join(lines))


def _generate_ingest_tasks(conn: sqlite3.Connection | None) -> None:
    gaps = _county_ingest_gaps(conn) if conn else []
    policy_blocked = [g for g in gaps if g.get("policy_blocked")]
    gaps = [g for g in gaps if not g.get("policy_blocked")]
    stuck = _stuck_pdfs()
    jail_stale = _jail_roster_stale(conn) if conn else []
    rq_errors = _log_tail_errors("rq-ingestion", 24)

    critical = [g for g in gaps if g["hours"] >= GAP_CRITICAL_HOURS]
    warn = [g for g in gaps if GAP_WARN_HOURS <= g["hours"] < GAP_CRITICAL_HOURS]

    lines = ["# Daily Pipeline Health Report", ""]

    # Policy-blocked sources are known, accepted outages. Show them in their
    # own section so they never read as a new failure or an outreach target.
    if policy_blocked:
        lines += [
            "## Known policy-blocked sources (accepted, not failures)",
            "",
        ]
        for g in policy_blocked[:10]:
            lines.append(f"- {_gap_line(g)}")
        if len(policy_blocked) > 10:
            lines.append(f"- ...and {len(policy_blocked) - 10} more")
        lines += [""]

    # County gaps
    lines += ["## County ingest gaps", ""]
    if critical:
        lines.append(f"**CRITICAL (>{GAP_CRITICAL_HOURS}h gap) — {len(critical)} counties:**")
        lines.append("")
        for g in critical[:10]:
            lines.append(f"- {_gap_line(g)}")
        lines.append("")
    if warn:
        lines.append(f"**WARNING (>{GAP_WARN_HOURS}h gap) — {len(warn)} counties:**")
        lines.append("")
        for g in warn[:5]:
            lines.append(f"- {_gap_line(g)}")
        lines.append("")
    if not critical and not warn:
        if policy_blocked:
            lines += ["All active counties within 72h window. ✓", ""]
        else:
            lines += ["All counties within 72h window. ✓", ""]

    # Stuck PDFs
    lines += ["## Stuck PDFs", ""]
    if stuck:
        lines.append(f"**{len(stuck)} PDFs stuck >{STUCK_PDF_HOURS}h in uploads/:**")
        lines.append("")
        for s in stuck[:5]:
            lines.append(f"- `{s['name']}` ({s['age_h']}h old)")
        if len(stuck) > 5:
            lines.append(f"- ...and {len(stuck) - 5} more")
        lines += [
            "",
            "For each: run diagnosis in report-only mode.",
            "If parse succeeds in dry-run: back up to uploads/retry/ then re-queue (Yellow tier).",
            "If parse fails: write diagnosis to agent-queue/ingest/ and escalate to blotter-dev.",
            "",
        ]
    else:
        lines += ["No stuck PDFs. ✓", ""]

    # Jail rosters
    lines += ["## Jail roster freshness", ""]
    if jail_stale:
        lines.append(f"**{len(jail_stale)} county jail rosters stale >4h:**")
        lines.append("")
        for j in jail_stale[:5]:
            lines.append(f"- {j['county'].title()}: {j['hours']}h since last update")
        lines.append("")
    else:
        lines += ["All jail rosters current. ✓", ""]

    if rq_errors:
        lines += ["## RQ ingestion errors (last 24h)", ""]
        for e in rq_errors[:5]:
            lines.append(f"- `{e.strip()}`")
        lines.append("")

    lines += [
        "## Known issues",
        "",
        "- Gallatin Zuercher portal: in SKIPPED_SOURCES since 2026-05-11. Verify with blotter-scraper.",
        "- 5 broken county adapters: Lewis and Clark, Cascade, Carbon, Valley, Unknown.",
        "- No new blotters since 2026-05-20 19:10 — confirm email worker is receiving source emails.",
        "",
    ]

    priority = "high" if (critical or len(stuck) >= 10) else "med"
    _write_item("ingest", "daily-pipeline-health", "green", "open", priority,
                "\n".join(lines))

    # Separate P0 triage task if stuck PDF backlog is large
    if len(stuck) >= 10:
        triage_lines = [
            f"# Stuck PDF Batch Triage — {len(stuck)} Files",
            "",
            "Batch-diagnose by age. Prioritize major counties (Gallatin, Missoula, Yellowstone).",
            "",
            "## Top 10 oldest",
            "",
        ]
        for s in stuck[:10]:
            triage_lines.append(f"- `{s['name']}` — {s['age_h']}h old")
        triage_lines += [
            "",
            "## Steps",
            "",
            "1. Identify county from filename pattern.",
            "2. Dry-run parse: `python3 processor.py --dry-run --file <path>`",
            "3. Classify: corrupt PDF / format change / parser bug / encoding issue.",
            "4. Success → back up + re-queue (Yellow). Failure → escalate to blotter-dev.",
            "",
        ]
        _write_item("ingest", "stuck-pdf-triage", "yellow", "open", "high",
                    "\n".join(triage_lines))


def _generate_dev_tasks(conn: sqlite3.Connection | None) -> None:
    new_counties_dir = QUEUE_ROOT / "new-counties"
    pending_counties: list[str] = []
    if new_counties_dir.exists():
        for item in sorted(new_counties_dir.iterdir()):
            if item.is_dir() and not item.name.startswith(("_", "archive")):
                pending_counties.append(item.name)

    lines = [
        "# Daily Dev Queue",
        "",
        "## Priority 1 — Court calendar WAF block (broken since 2026-05-17)",
        "",
        "All 100+ MT courts returning 'Request Rejected' on pubcourts.mt.gov.",
        "Root cause: the server is blocking our IP, user-agent, or request pattern.",
        "",
        "Investigation steps:",
        "1. Check `services/court/colj_portal_scraper.py` — review `_login()` method.",
        "2. Test if rotating the user-agent header resolves the block.",
        "3. Check if adding Referer header or increasing wait time helps.",
        "4. Draft minimal fix as a red-tier proposal in agent-queue/dev/.",
        "",
        "## Priority 2 — Gallatin Zuercher recovery",
        "",
        "Gallatin is in SKIPPED_SOURCES at `services/ingestion/jail_bookings.py:61`.",
        "When blotter-scraper confirms the portal returns valid data, draft the 2-line",
        "removal from SKIPPED_SOURCES as a red-tier proposal.",
        "",
        "## Priority 3 — 5 broken county adapters",
        "",
        "Investigate each; determine if source changed format or feed is dead:",
        "- Lewis and Clark County",
        "- Cascade County",
        "- Carbon County",
        "- Valley County",
        "- Unknown (check for agency normalization issue in blotter parser)",
        "",
    ]

    if pending_counties:
        lines += [
            "## New county adapter scaffolding",
            "",
            f"{len(pending_counties)} counties queued in agent-queue/new-counties/:",
            "",
        ]
        for c in pending_counties[:5]:
            lines.append(f"- {c}")
        lines += [
            "",
            "For each: scaffold adapter using `services/ingestion/fetchers/` as template.",
            "Submit scaffolded file as red-tier proposal; do not merge without Jon approval.",
            "",
        ]

    _write_item("dev", "daily-dev-queue", "green", "open", "high",
                "\n".join(lines))


def _generate_civic_tasks(conn: sqlite3.Connection | None) -> None:
    gaps = _county_ingest_gaps(conn) if conn else []
    policy_blocked = [g for g in gaps if g.get("policy_blocked")]
    long_silent = [
        g for g in gaps if not g.get("policy_blocked") and g["hours"] >= 7 * 24
    ]

    lines = ["# Daily Civic Work", ""]

    if long_silent:
        lines += [
            f"## County outreach targets — {len(long_silent)} counties silent >7 days",
            "",
            "Draft a polite check-in email for each (do NOT send — red tier).",
            "Save each draft to agent-queue/civic/. Use county-outreach-email skill template.",
            "",
        ]
        for g in long_silent[:5]:
            lines.append(f"- {_gap_line(g)}")
        if len(long_silent) > 5:
            lines.append(f"- ...and {len(long_silent) - 5} more")
        lines.append("")
    else:
        if policy_blocked:
            lines += ["No active counties silent >7 days. ✓", ""]
        else:
            lines += ["No counties silent >7 days. ✓", ""]

    # Policy-blocked sources are not outreach targets: the agency has disabled
    # public access, so a check-in email would be noise. List them for context
    # only, so the report documents the accepted outage without drafting mail.
    if policy_blocked:
        lines += [
            "## Known policy-blocked sources (not outreach targets)",
            "",
            "These agencies have disabled public inmate access; the source stays "
            "enabled in the registry and is skipped by the hourly sweep. They are "
            "known outages, not new failures, and must not generate outreach emails.",
            "",
        ]
        for g in policy_blocked[:5]:
            lines.append(f"- {_gap_line(g)}")
        if len(policy_blocked) > 5:
            lines.append(f"- ...and {len(policy_blocked) - 5} more")
        lines += [""]

    lines += [
        "## Source expansion research",
        "",
        "Research the following for jail rosters / blotter PDFs / CrimeMapping feeds:",
        "- Beaverhead County: beaverheadcountymt.gov/departments/sheriff/",
        "- Big Horn County: bighorncountymt.gov/239/Detention",
        "- Chouteau County: research sheriff page",
        "- Glacier County: glaciercounty.org sheriff page",
        "- Hill County / Havre PD: expand beyond image-based emails",
        "",
        "For each: document findings in agent-queue/civic/. If source found, draft",
        "source entry for blotter-dev/blotter-scraper.",
        "",
        "## Roster maintenance",
        "",
        "Review agent-queue/civic/_roster.yaml:",
        "- Flag contacts with no outreach in >60 days for refresh.",
        "- Add newly discovered sheriff/PIO contacts.",
        "- Update last_contact_at for any counties contacted this week.",
        "",
    ]

    priority = "high" if long_silent else "med"
    _write_item("civic", "daily-civic-work", "green", "open", priority,
                "\n".join(lines))


def _generate_scraper_tasks(conn: sqlite3.Connection | None) -> None:
    # (log stem, cron job-name aliases, label, expected cadence)
    scrapers = [
        ("jail_booking_ingest",
         ("jail_booking_ingest_hourly", "jail_booking_ingest_statewide_daily"),
         "Jail rosters (all counties)", "4h"),
        ("missoula_fetcher", ("missoula_public_report",),
         "Missoula public report", "1h"),
        ("crimemapping", ("crimemapping_fetcher",),
         "CrimeMapping 8 MT agencies", "12h"),
        ("whitefish_fetcher", (),
         "Whitefish PD blotter", "6h"),
        ("mhp_crashes", (),
         "MHP crash news releases", "24h"),
        ("sex_offender_sync", ("sex_offender_sync", "sex_offender_delta"),
         "MT sex/violent offender registry", "8h"),
        ("missing_person_sync", ("missing_person_sync",),
         "MT missing persons watch", "1h"),
        ("bozeman_calls", (),
         "Bozeman PD calls-for-service", "1h"),
    ]

    lines = ["# Daily Scraper Health Check", "", "## Active scraper status", ""]
    any_problem = False
    for log_name, cron_aliases, label, expected in scrapers:
        line, problem = _scraper_status(log_name, cron_aliases, label, expected)
        any_problem = any_problem or problem
        lines.append(line)
    lines.append("")
    lines.append(
        "✓ = latest job finished OK with a real timestamp. ⚠ = missing log/"
        "no schedule, a run that did not finish OK, or errors during the "
        "latest run."
    )
    lines.append("")

    lines += [
        "## Gallatin Zuercher recovery check",
        "",
        "URL: https://gallatin-so-mt.zuercherportal.com/api/inmates",
        "Status (2026-05-11): maintenance mode (in SKIPPED_SOURCES).",
        "Action: HTTP GET to API endpoint. If HTTP 200 + valid JSON array:",
        "  → Write recovery item to agent-queue/ingest/ for blotter-dev to re-enable.",
        "",
        "## Court calendar recovery check",
        "",
        "URL: https://coljportal.pubcourts.mt.gov/fullcourtweb/start.do",
        "Status (2026-05-17): WAF blocking — all courts return 'Request Rejected'.",
        "Action: attempt HEAD request. If no longer blocking, note in agent-queue/ingest/.",
        "If still blocked: confirm status, escalate to blotter-dev for user-agent fix.",
        "",
    ]

    priority = "high" if any_problem else "med"
    _write_item("ops", "daily-scraper-health", "green", "open", priority,
                "\n".join(lines))


def _generate_parser_tasks(conn: sqlite3.Connection | None) -> None:
    audit_backlog = _post_audit_backlog(conn) if conn else 0
    rq_parse_errors = _log_tail_errors("rq-parsing", 24)
    image_errors = _log_tail_errors("email_image_blotter", 24)

    lines = [
        "# Daily Parse Quality Audit",
        "",
        "## Parse success rate — run this query",
        "",
        "```sql",
        "SELECT",
        "    LOWER(county) AS county,",
        "    COUNT(*) AS total,",
        "    SUM(CASE WHEN parse_error IS NULL THEN 1 ELSE 0 END) AS ok,",
        "    ROUND(100.0 * SUM(CASE WHEN parse_error IS NULL THEN 1 ELSE 0 END)",
        "          / COUNT(*), 1) AS pct",
        "FROM blotters",
        "WHERE created_at >= datetime('now', '-7 days')",
        "GROUP BY LOWER(county)",
        "HAVING pct < 95 OR total = 0",
        "ORDER BY pct ASC;",
        "```",
        "",
        "Flag any county below 95% to blotter-dev immediately.",
        "",
        "## Record spot-check",
        "",
        "For 5 random counties, inspect 3 recent records each:",
        "- Name field: proper format, no special chars or truncation.",
        "- Charges: not empty, not garbled.",
        "- Date: within the last 90 days.",
        "- Agency: normalized county/city name.",
        "",
        "Alert on: empty charges, garbled names, dates >3 months ago.",
        "",
    ]

    if audit_backlog > 0:
        lines += [
            f"## PII audit backlog — {audit_backlog} posts pending",
            "",
            "Run blotter_auditor.py --all-pending in dry-run to check scope.",
            "Report count and top priority posts to ops digest.",
            "",
        ]

    if rq_parse_errors:
        lines += ["## RQ parsing errors (last 24h)", ""]
        for e in rq_parse_errors[:5]:
            lines.append(f"- `{e.strip()}`")
        lines.append("")

    if image_errors:
        lines += ["## Image blotter errors (Havre PD)", ""]
        for e in image_errors[:3]:
            lines.append(f"- `{e.strip()}`")
        lines.append("")
    else:
        lines += ["## Image blotter (Havre PD)", "", "No errors in last 24h. ✓", ""]

    priority = "high" if (rq_parse_errors or audit_backlog > 50) else "med"
    _write_item("ingest", "daily-parse-audit", "green", "open", priority,
                "\n".join(lines))


def _top_pages(conn: sqlite3.Connection | None = None, days: int = 7, limit: int = 10) -> list[dict]:
    """Return top pages by view count over the last N days.

    Reads from `page_views.db` (the dedicated local-only table for
    page-view analytics) rather than the main `blotter.db`. The optional
    `conn` arg is preserved for backward compatibility with test
    fixtures; production callers should leave it None.
    """
    pv = conn if conn is not None else _open_page_views()
    if pv is None:
        return []
    try:
        rows = pv.execute(
            "SELECT path, COUNT(*) AS views FROM page_views "
            "WHERE created_at >= datetime('now', ?) "
            "GROUP BY path ORDER BY views DESC LIMIT ?",
            (f"-{days} days", limit),
        ).fetchall()
        return [{"path": r["path"], "views": r["views"]} for r in rows]
    except Exception:
        return []
    finally:
        if conn is None:
            try:
                pv.close()
            except Exception:
                pass


def _top_referrers(conn: sqlite3.Connection | None = None, days: int = 7, limit: int = 10) -> list[dict]:
    """Return top external referrers over the last N days. See `_top_pages`."""
    pv = conn if conn is not None else _open_page_views()
    if pv is None:
        return []
    try:
        rows = pv.execute(
            "SELECT referrer, COUNT(*) AS visits FROM page_views "
            "WHERE created_at >= datetime('now', ?) "
            "AND referrer IS NOT NULL AND referrer != '' "
            "GROUP BY referrer ORDER BY visits DESC LIMIT ?",
            (f"-{days} days", limit),
        ).fetchall()
        return [{"referrer": r["referrer"], "visits": r["visits"]} for r in rows]
    except Exception:
        return []
    finally:
        if conn is None:
            try:
                pv.close()
            except Exception:
                pass


def _total_views(days: int, conn: sqlite3.Connection | None = None) -> int:
    """Return total page views in the last N days. See `_top_pages`."""
    pv = conn if conn is not None else _open_page_views()
    if pv is None:
        return 0
    try:
        row = pv.execute(
            "SELECT COUNT(*) AS n FROM page_views WHERE created_at >= datetime('now', ?)",
            (f"-{days} days",),
        ).fetchone()
        return int(row["n"]) if row else 0
    except Exception:
        return 0
    finally:
        if conn is None:
            try:
                pv.close()
            except Exception:
                pass


# Weekly research track: day-of-week → (slug, title, body-intro)
_GROWTH_WEEKLY_TRACKS: dict[int, tuple[str, str, str]] = {
    0: (  # Monday
        "seo-audit",
        "Weekly SEO Audit",
        """Search for high-intent Montana queries that residents use to find crime and court records.
Examples: "Cascade County arrests", "Missoula jail roster", "Montana court records [county]",
"[city] police blotter", "Montana sex offender registry", "missing persons Montana".

For each: check if mtblotter.com appears in top 10 results. Note position and any competing pages.

**Deliverables (all Green/Yellow tier):**
1. List 5 keywords the site could rank for but currently doesn't — note search volume estimate.
2. For 2 existing high-traffic pages, identify one on-page SEO improvement (title tag, meta description, H1, internal links).
3. Draft improved title tag + meta description for one page. Save as Red-tier proposal in agent-queue/growth/.
""",
    ),
    1: (  # Tuesday
        "social-drafts",
        "Weekly Social Media Drafts",
        """Write 5 ready-to-post social media updates based on top recent content from mtblotter.com.

Query `posts` and `blog_posts` tables for content published in the last 3 days.
Pick posts with the highest public interest (unusual charges, large arrest sweeps, notable names if public figures).

**Format each draft:**
- Platform: Facebook OR X (Twitter)
- Text: 1-3 sentences, factual, no sensationalism. Link to the post.
- Suggested hashtags: #Montana #MontanaNews #[County]

Save all 5 drafts to `agent-queue/growth/YYYYMMDD-social-drafts.md` as a **Red-tier item** — do NOT post without Jon's approval.
""",
    ),
    2: (  # Wednesday
        "link-building",
        "Weekly Link Building Research",
        """Identify Montana online communities and outlets that could link to or share mtblotter.com content.

Research targets:
- Montana subreddits: r/Montana, r/missoula, r/billings, r/greatfalls, r/bozeman
- Local Facebook groups for each major county
- Montana newspaper sites (Billings Gazette, Missoulian, Great Falls Tribune, Bozeman Daily Chronicle)
- Montana civic blogs, local government sites, public defender offices
- County library websites that link to local news

**Deliverables:**
1. List 5 specific communities + the type of content they'd share most.
2. For 2 communities: draft a specific, non-spammy post or outreach message tied to recent content.
3. Identify 1 Montana publication that could be approached for a reciprocal link or guest post.

Save as Yellow-tier item. Outreach drafts that involve external contact → Red tier.
""",
    ),
    3: (  # Thursday
        "email-strategy",
        "Weekly Email Strategy",
        """Analyze the morning briefing email performance and propose improvements.

Check:
- `subscribers` table: total count, recent signups, unsubscribe rate if tracked.
- `morning_briefing.py` / `logs/briefing.log`: any errors or send failures in last 7 days.

**Deliverables:**
1. Draft 3 subject line variants for the next morning briefing (A/B test candidates).
   Current style: factual headline. Test: question format, "X arrests in [county]", local angle.
2. Propose one structural improvement to the email format (e.g., add county traffic stats, add "most wanted" section, add court filing highlight).
3. If subscriber count < 1000: propose 2 ways to grow the list (e.g., prominent signup CTA on top pages).

Save as Yellow-tier item.
""",
    ),
    4: (  # Friday
        "paid-ads-research",
        "Weekly Paid Advertising Research",
        """Research paid advertising options for driving qualified Montana traffic to mtblotter.com.

Research (web search, no spend):
- **Google Ads**: What does a local news/crime blotter campaign look like? What keywords, match types, and landing pages work for local news? Estimate CPC for Montana local intent keywords.
- **Facebook/Meta Ads**: What audience targeting options exist for Montana residents interested in local news and public safety? What ad formats perform best for news sites?
- **Reddit Ads**: r/Montana sponsorship options, cost, typical CTR for local news.

**Deliverable (Red tier — proposal only):**
Draft a campaign brief:
- Platform recommendation (1-2 platforms to start)
- Audience targeting spec
- Suggested monthly budget range ($50-$500)
- 2 ad creative concepts (headline + body copy)
- Landing page recommendation (which site page to drive to)
- Success metric (target CPC, CTR, sessions/day)

Save as `agent-queue/growth/YYYYMMDD-paid-ads-brief.md` — Red tier, requires Jon approval before any spend.
""",
    ),
    5: (  # Saturday
        "content-gap-analysis",
        "Weekly Content Gap Analysis",
        """Find high-volume Montana search queries that mtblotter.com doesn't cover well.

Search for what Montanans ask Google about crime, arrests, courts, and public records.
Think: "[county] sheriff", "[city] police news", "Montana parole search", "Montana warrant search",
"Montana public records", "free background check Montana", "court case lookup Montana".

**Deliverables:**
1. List 5 content gaps — topics people search for that the site either doesn't cover or has thin content on.
2. For each gap: note estimated search intent (informational vs. transactional) and whether it's achievable.
3. Propose 3 specific blog post topics to `blotter-dev` that could capture search traffic.
   Include: suggested title, target keyword, rough outline (3 H2s), and why it would rank.

Save as Yellow-tier item in agent-queue/growth/. Blog post proposals also go to agent-queue/dev/.
""",
    ),
    6: (  # Sunday
        "weekly-growth-review",
        "Weekly Growth Strategy Review",
        """Review all growth work done this week and write a weekly growth summary.

1. List all items written to agent-queue/growth/ this week (ls by date).
2. For each: one-line summary of the recommendation and its estimated impact (High/Med/Low).
3. Note any Red-tier items pending Jon's review.
4. Score this week's top 3 opportunities by: impact × feasibility (1-5 each).
5. Identify one growth experiment to prioritize next week.

Write the summary to `agent-queue/growth/YYYYMMDD-weekly-growth-review.md`.

Also query the DB for this week's total page views vs. last week and include the delta.
""",
    ),
}


def _generate_growth_tasks(conn: sqlite3.Connection | None) -> None:
    now = _utcnow()
    dow = now.weekday()  # 0=Monday … 6=Sunday

    # ── Daily intelligence report ────────────────────────────────────────────
    # Page-view helpers read page_views.db directly. Never pass the main
    # blotter connection here — it has no page_views table, which silently
    # produced "DB unavailable" in the growth item.
    views_7d = _total_views(7)
    views_1d = _total_views(1)
    top_pages = _top_pages(days=7)
    top_refs = _top_referrers(days=7)

    lines = ["# Daily Growth Intelligence", ""]

    lines += [f"## Traffic snapshot (last 7 days)", ""]
    if views_7d:
        lines.append(f"- Total views (7d): **{views_7d:,}**")
        lines.append(f"- Views yesterday: **{views_1d:,}**")
        daily_avg = round(views_7d / 7)
        trend = "↑ above" if views_1d > daily_avg else "↓ below"
        lines.append(f"- 7-day daily average: {daily_avg:,} — yesterday was {trend} average")
        lines.append("")
    else:
        lines += ["*(DB unavailable — run queries manually)*", ""]

    lines += ["## Top pages (last 7 days)", ""]
    if top_pages:
        for p in top_pages:
            lines.append(f"- `{p['path']}` — {p['views']:,} views")
    else:
        lines.append("- Run: `SELECT path, COUNT(*) FROM page_views WHERE created_at >= datetime('now','-7 days') GROUP BY path ORDER BY 2 DESC LIMIT 10;`")
    lines.append("")

    lines += ["## Top referrers (last 7 days)", ""]
    if top_refs:
        for r in top_refs:
            lines.append(f"- `{r['referrer']}` — {r['visits']:,} visits")
    else:
        lines.append("- Run: `SELECT referrer, COUNT(*) FROM page_views WHERE created_at >= datetime('now','-7 days') AND referrer != '' GROUP BY referrer ORDER BY 2 DESC LIMIT 10;`")
    lines.append("")

    lines += [
        "## Today's growth tasks",
        "",
        "1. Identify the single top-performing page above and check: Is there a clear CTA, share button, or email signup? If not, draft a Yellow-tier improvement proposal.",
        "2. Look at the top referrer — is it a community or site we should engage with more? If yes, note in weekly link-building research.",
        "3. Flag any path with unusually high traffic today for social media promotion (Red tier).",
        "",
    ]

    _write_item("growth", "growth-intel", "green", "open", "high", "\n".join(lines))

    # ── Weekly research track ────────────────────────────────────────────────
    if dow in _GROWTH_WEEKLY_TRACKS:
        slug, title, body = _GROWTH_WEEKLY_TRACKS[dow]
        _write_item("growth", slug, "green", "open", "med", f"# {title}\n\n{body}")


# ── Main ─────────────────────────────────────────────────────────────────────

def run() -> None:
    today = _utcnow().strftime("%Y-%m-%d")
    print(f"[daily_planner] {today} — generating autonomous agent tasks")

    _archive_old_items(max_age_days=2)
    print("  ✓ archived stale agent-queue items")

    conn = _open_db()
    if conn is None:
        print("[daily_planner] WARNING: could not open DB — generating tasks from logs only")

    try:
        _generate_ops_tasks(conn)
        print("  ✓ ops — daily-ops-check written")

        _generate_ingest_tasks(conn)
        print("  ✓ ingest — daily-pipeline-health + stuck-pdf-triage written")

        _generate_dev_tasks(conn)
        print("  ✓ dev — daily-dev-queue written")

        _generate_civic_tasks(conn)
        print("  ✓ civic — daily-civic-work written")

        _generate_scraper_tasks(conn)
        print("  ✓ ops — daily-scraper-health written")

        _generate_parser_tasks(conn)
        print("  ✓ ingest — daily-parse-audit written")

        _generate_growth_tasks(conn)
        print("  ✓ growth — growth-intel + weekly track written")

    finally:
        if conn:
            conn.close()

    print(f"[daily_planner] done — tasks written to {QUEUE_ROOT}")


if __name__ == "__main__":
    run()
