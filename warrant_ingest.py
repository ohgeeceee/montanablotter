#!/usr/bin/env python3
"""
warrant_ingest.py
=================
CLI for fetching and storing Montana county warrant lists.

Usage:
    python3 warrant_ingest.py --list
    python3 warrant_ingest.py --county rosebud [--dry-run]
    python3 warrant_ingest.py --all [--dry-run]

Cron (every 6 hours):
    0,6,12,18 * * * ... warrant_ingest.py --all

Exit codes:
    0  every enabled source fetched successfully (or published zero warrants)
    1  at least one enabled source errored (dead URL, timeout, HTTP >= 400)

Per-source results are logged as one line each plus a summary block, so a run
that partially failed is never reported as fully healthy.
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(__file__))

import config
from services.ingestion.http_client import make_ingest_session, public_dns_fallback
from services.ingestion.warrants.models import ensure_warrant_schema
from services.ingestion.warrants.scraper import (
    DISABLED_SOURCES,
    SOURCES,
    USER_AGENT,
    fetch_warrants_for_county,
    resolve_stale_warrants,
    upsert_warrants,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("warrant_ingest")

DB_PATH = getattr(config, "DB_PATH", "/root/montanablotter/blotter.db")

PROBE_TIMEOUT = 20


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _probe_source(url: str) -> tuple[bool, str]:
    """Cheap reachability probe for a source page.

    Returns (reachable, reason). Used to separate "the county posted no
    warrants" (page loads fine, nothing parsable) from "the source is dead"
    (DNS failure, expired certificate, HTTP 403/404/410, WAF block).
    """
    session = make_ingest_session(user_agent=USER_AGENT)
    try:
        with public_dns_fallback():
            resp = session.get(url, timeout=PROBE_TIMEOUT, allow_redirects=True)
        if resp.status_code >= 400:
            return False, f"HTTP {resp.status_code}"
        return True, f"HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return False, str(exc)[:240]
    finally:
        session.close()


def _backfill_source_slug(conn: sqlite3.Connection) -> int:
    """Assign source_slug to legacy rows by matching the source URL host.

    Rows written before the source_slug column existed have no attribution,
    which made it impossible to scope stale-record resolution per source.
    """
    rows = conn.execute(
        "SELECT id, source_url FROM warrants WHERE source_slug = ''"
    ).fetchall()
    if not rows:
        return 0
    host_to_slug: dict[str, str] = {}
    for slug, meta in SOURCES.items():
        try:
            host_to_slug[urlparse(meta["url"]).netloc.lower()] = slug
        except Exception:  # noqa: BLE001
            continue
    updated = 0
    for row in rows:
        host = urlparse(row["source_url"] or "").netloc.lower()
        slug = host_to_slug.get(host)
        if not slug:
            continue
        cur = conn.execute(
            "UPDATE warrants SET source_slug = ? WHERE id = ? AND source_slug = ''",
            (slug, row["id"]),
        )
        updated += cur.rowcount
    if updated:
        conn.commit()
    return updated


def _run_source(slug: str, run_ts: str, dry_run: bool) -> dict:
    """Fetch one source and return a per-source result record."""
    source = SOURCES.get(slug, {})
    county = source.get("county", slug)
    result = {
        "slug": slug,
        "county": county,
        "status": "empty",
        "records": 0,
        "new": 0,
        "updated": 0,
        "resolved": 0,
        "detail": "",
    }
    if slug in DISABLED_SOURCES:
        result.update(status="disabled", detail=DISABLED_SOURCES[slug])
        logger.warning("Skipping disabled warrant source %s (%s): %s", slug, county, DISABLED_SOURCES[slug])
        return result

    logger.info("Fetching warrants for %s (%s)...", county, slug)
    try:
        records = fetch_warrants_for_county(slug)
    except Exception as exc:  # noqa: BLE001 - per-source isolation
        result.update(status="error", detail=str(exc)[:240])
        logger.exception("Error fetching warrants for %s (%s)", county, slug)
        return result

    result["records"] = len(records)
    if not records:
        reachable, reason = _probe_source(source.get("url", ""))
        if reachable:
            result["detail"] = "reachable but no warrant postings parsed"
        else:
            result.update(status="error", detail=reason)
            logger.warning("Source %s (%s) is unreachable: %s", slug, county, reason)
        return result

    if dry_run:
        result["status"] = "ok"
        result["detail"] = f"{len(records)} record(s) (dry run)"
        return result

    conn = _get_conn()
    try:
        ensure_warrant_schema(conn)
        result["new"], result["updated"] = upsert_warrants(conn, records, run_ts, slug)
        active_ids = {r.source_record_id for r in records}
        result["resolved"] = resolve_stale_warrants(
            conn, county, active_ids, run_ts, slug
        )
    except Exception as exc:  # noqa: BLE001
        result.update(status="error", detail=f"write failed: {exc}"[:240])
        logger.exception("Error writing warrants for %s (%s)", county, slug)
        return result
    finally:
        conn.close()

    result["status"] = "ok"
    result["detail"] = f"{len(records)} record(s)"
    return result


def _print_summary(results: list[dict], total_new: int, total_updated: int) -> int:
    counts = Counter(r["status"] for r in results)
    logger.info(
        "Warrant ingest summary: sources=%d ok=%d empty=%d error=%d disabled=%d new=%d updated=%d resolved=%d",
        len(results),
        counts.get("ok", 0),
        counts.get("empty", 0),
        counts.get("error", 0),
        counts.get("disabled", 0),
        total_new,
        total_updated,
        sum(r["resolved"] for r in results),
    )
    if counts.get("error"):
        logger.warning(
            "%d enabled source(s) errored — this run is NOT fully healthy:",
            counts["error"],
        )
        for r in results:
            if r["status"] == "error":
                logger.warning(
                    "  ERROR %s (%s): %s", r["slug"], r["county"], r["detail"]
                )
    else:
        logger.info("All enabled sources fetched without errors.")
    return 1 if counts.get("error") else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Montana county warrant lists.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--list", action="store_true", help="Print available county sources.")
    group.add_argument("--county", metavar="SLUG", help="Fetch warrants for one county slug.")
    group.add_argument("--all", action="store_true", help="Fetch warrants for all registered counties.")
    parser.add_argument("--dry-run", action="store_true", help="Print records without writing to DB.")
    args = parser.parse_args()

    if args.list:
        print(f"{'Slug':<20} {'County':<20} URL")
        print("-" * 80)
        for slug, meta in sorted(SOURCES.items()):
            print(f"{slug:<20} {meta['county']:<20} {meta['url']}")
        return 0

    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    if args.county:
        result = _run_source(args.county, run_ts, args.dry_run)
        print(
            f"{result['county']} ({result['slug']}): {result['records']} record(s), "
            f"{result['new']} new, {result['updated']} updated, "
            f"{result['resolved']} resolved [{result['status']}]"
        )
        if result["detail"] and result["status"] != "ok":
            print(f"  detail: {result['detail']}")
        return 0 if result["status"] != "error" else 1

    if not args.dry_run:
        conn = _get_conn()
        try:
            ensure_warrant_schema(conn)
            backfilled = _backfill_source_slug(conn)
            if backfilled:
                logger.info("Backfilled source_slug on %d existing warrant row(s).", backfilled)
        finally:
            conn.close()

    results = []
    total_new = total_updated = 0
    for slug in sorted(SOURCES):
        result = _run_source(slug, run_ts, args.dry_run)
        results.append(result)
        total_new += result["new"]
        total_updated += result["updated"]
        logger.info(
            "%s [%s] %s: %d record(s), %d new, %d updated, %d resolved — %s",
            result["county"],
            result["slug"],
            result["status"],
            result["records"],
            result["new"],
            result["updated"],
            result["resolved"],
            result["detail"],
        )

    if not args.dry_run:
        logger.info("Done. Total: %d new, %d updated.", total_new, total_updated)

    return _print_summary(results, total_new, total_updated)


if __name__ == "__main__":
    raise SystemExit(main())