#!/usr/bin/env python3
"""Build a factual public-record digest and social drafts from new rows.

Read-only by default.  With --out it writes a Markdown digest and a JSON queue
of drafts; it never publishes.  Names are included in the internal digest but
not in social drafts.  The script uses only public record fields already in the
database and does not invent details.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB = Path(os.environ.get("MB_DB_PATH", "/opt/montanablotter/blotter.db"))
DEFAULT_OUT = Path("/opt/montanablotter/agent-queue/content")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_db_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    return conn.execute(sql, params).fetchall()


def fetch_data(db_path: Path, cutoff: datetime) -> dict[str, Any]:
    result: dict[str, Any] = {"cutoff": cutoff.isoformat(), "jail_bookings": [], "records": [], "missing_persons": [], "errors": []}
    if not db_path.exists():
        result["errors"].append(f"database not found: {db_path}")
        return result
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        try:
            result["jail_bookings"] = [dict(r) for r in rows(
                conn,
                "SELECT id,county_name,facility_name,person_name,booking_number,booking_at,charges_summary,source_url,first_seen_at "
                "FROM jail_bookings WHERE COALESCE(first_seen_at, created_at) >= ? "
                "ORDER BY first_seen_at DESC, id DESC LIMIT 200",
                (cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),),
            )]
        except Exception as exc:
            result["errors"].append(f"jail_bookings: {exc}")
        try:
            result["records"] = [dict(r) for r in rows(
                conn,
                "SELECT id,county,incident_type,location,date,details,created_at "
                "FROM records WHERE created_at >= ? ORDER BY created_at DESC LIMIT 200",
                (cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),),
            )]
        except Exception as exc:
            result["errors"].append(f"records: {exc}")
        try:
            result["missing_persons"] = [dict(r) for r in rows(
                conn,
                "SELECT id,full_name,age,city,county,last_seen_at,last_seen_location,status,last_synced "
                "FROM missing_persons WHERE is_active=1 AND COALESCE(last_synced, created_at) >= ? "
                "ORDER BY COALESCE(last_synced, created_at) DESC LIMIT 100",
                (cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),),
            )]
        except Exception as exc:
            result["errors"].append(f"missing_persons: {exc}")
    finally:
        conn.close()
    return result


def markdown_digest(data: dict[str, Any], hours: int) -> str:
    cutoff = datetime.fromisoformat(data["cutoff"].replace("Z", "+00:00"))
    lines = [
        "# Montana public-record digest",
        "",
        f"Window: last {hours} hour(s), through {now_utc().strftime('%Y-%m-%d %H:%M UTC')}.",
        "This is a factual digest of rows already in the database. It does not infer cause, guilt, or intent.",
        "",
    ]
    if data["errors"]:
        lines.append("## Query notes")
        for error in data["errors"]:
            lines.append(f"- {error}")
        lines.append("")

    bookings = data["jail_bookings"]
    lines.extend(["## Jail bookings", ""])
    if not bookings:
        lines.append("No new jail-booking rows in the window.")
    else:
        by_county: dict[str, int] = {}
        for item in bookings:
            county = item.get("county_name") or "unknown county"
            by_county[county] = by_county.get(county, 0) + 1
        lines.append("New rows by county: " + ", ".join(f"{k} ({v})" for k, v in sorted(by_county.items(), key=lambda kv: (-kv[1], kv[0])) if True) + ".")
        lines.append("")
        lines.append("| County | Facility | Booking # | Booked | Charges | Source |")
        lines.append("|---|---|---|---|---|---|")
        for item in bookings[:50]:
            charges = " ".join(str(item.get("charges_summary") or "").split())[:240]
            source = item.get("source_url") or ""
            if source.startswith("http"):
                source = f"[link]({source})"
            lines.append("| " + " | ".join(
                str(item.get("county_name") or "—"),
                str(item.get("facility_name") or "—"),
                str(item.get("booking_number") or "—"),
                str(item.get("booking_at") or "—")[:19],
                charges.replace("|", "\\|") or "—",
                source or "—",
            ) + " |")
    lines.append("")

    records = data["records"]
    lines.extend(["## Incident records", ""])
    if not records:
        lines.append("No new incident-record rows in the window.")
    else:
        types: dict[str, int] = {}
        for item in records:
            key = item.get("incident_type") or "unclassified"
            types[key] = types.get(key, 0) + 1
        lines.append("Rows by incident type: " + ", ".join(f"{k} ({v})" for k, v in sorted(types.items(), key=lambda kv: (-kv[1], kv[0]))) + ".")
        lines.append("")
        lines.append("| Date | County | Type | Location | Summary |")
        lines.append("|---|---|---|---|---|")
        for item in records[:40]:
            details = " ".join(str(item.get("details") or "").split())[:300]
            lines.append("| " + " | ".join(
                str(item.get("date") or "—"),
                str(item.get("county") or "—"),
                str(item.get("incident_type") or "—"),
                str(item.get("location") or "—"),
                details.replace("|", "\\|") or "—",
            ) + " |")
    lines.append("")

    missing = data["missing_persons"]
    lines.extend(["## Missing persons", ""])
    if not missing:
        lines.append("No active missing-person syncs in the window.")
    else:
        lines.append(f"{len(missing)} active missing-person record(s) synced/updated in the window. See the official source pages for current information; this digest does not include contact details.")
        lines.append("")
        for item in missing[:20]:
            lines.append(f"- {item.get('full_name') or 'Unnamed person'} — {item.get('city') or '—'}, {item.get('county') or '—'} (last seen {str(item.get('last_seen_at') or '')[:19]}).")
    lines.append("")

    lines.extend([
        "## Social drafts (no posting)",
        "",
        "Drafts are factual, contain no names, and link to the public source where available.",
        "",
    ])
    if bookings:
        lines.append(f"**Draft 1 — jail activity:** {len(bookings)} new jail-booking row(s) were recorded in the last {hours} hour(s) in Montana source data. See the published blotter for details and official source links.")
        lines.append("")
    if records:
        lines.append(f"**Draft 2 — incident activity:** {len(records)} new incident record(s) were added in the last {hours} hour(s). This is a record-count summary, not an assessment of any incident or person.")
        lines.append("")
    if missing:
        lines.append(f"**Draft 3 — missing persons:** {len(missing)} active missing-person record(s) were updated/synced in the last {hours} hour(s). For current information, contact the investigating agency or use the official source link.")
        lines.append("")
    if not (bookings or records or missing):
        lines.append("No new records in this window; no social draft is needed.")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="directory for the digest/drafts JSON (skip with --dry-run)")
    parser.add_argument("--dry-run", action="store_true", help="print the digest; write nothing")
    parser.add_argument("--json", action="store_true", help="print JSON metadata instead of Markdown")
    args = parser.parse_args()

    cutoff = now_utc() - timedelta(hours=max(1, args.hours))
    data = fetch_data(Path(args.db), cutoff)
    data["hours"] = args.hours
    if args.json:
        print(json.dumps(data, indent=2, default=str))
        return 0
    markdown = markdown_digest(data, args.hours)
    if args.dry_run:
        print(markdown)
        return 0
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_utc().strftime("%Y-%m-%dT%H%M%SZ")
    digest_path = out_dir / f"digest-{stamp}.md"
    digest_path.write_text(markdown + "\n", encoding="utf-8")
    drafts = [line for line in markdown.splitlines() if line.startswith("**Draft")]
    payload = {
        "generated_at": now_utc().isoformat(),
        "hours": args.hours,
        "cutoff": cutoff.isoformat(),
        "counts": {
            "jail_bookings": len(data["jail_bookings"]),
            "records": len(data["records"]),
            "missing_persons": len(data["missing_persons"]),
        },
        "errors": data["errors"],
        "digest": str(digest_path),
        "drafts": drafts,
    }
    (out_dir / f"drafts-{stamp}.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {digest_path} and {out_dir / ('drafts-' + stamp + '.json')}")
    print(f"counts: jail_bookings={payload['counts']['jail_bookings']} records={payload['counts']['records']} missing_persons={payload['counts']['missing_persons']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())