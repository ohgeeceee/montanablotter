#!/usr/bin/env python3
"""Probe every jail-roster source that is switched off, and report what it would yield.

A disabled source is skipped entirely by the orchestrator (`_load_sources` filters
`is_enabled=1`), so `jail_bookings.py --county <slug>` prints nothing and exits 0 for
these counties. That silence is easy to mistake for "no roster available" when the
real question is "would enabling this produce records?".

This probe bypasses the enable flag and calls `_fetch_records_for_source()` directly,
which is the same code path a real sweep uses. Read-only: no DB writes, no enable
flags touched.

Usage:
    PYTHONPATH=/opt/montanablotter venv/bin/python3 scripts/ops/probe_disabled_rosters.py
    ... --county rosebud,teton    # subset
    ... --all                     # include counties already enabled

Per-county wall clock is capped (default 150s) so one OCR/Playwright county cannot
stall the run. Output is a table plus JSON at reports/disabled_roster_probe.json.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import signal
import sqlite3
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = Path(os.environ.get("MB_DB_PATH", ROOT / "blotter.db"))
OUT_PATH = ROOT / "reports" / "disabled_roster_probe.json"


class _Timeout(Exception):
    pass


def _alarm(signum, frame):
    raise _Timeout("per-county timeout")


def load_module():
    """Load jail_bookings.py as a module without running main()."""
    spec = importlib.util.spec_from_file_location(
        "jb_probe", ROOT / "services" / "ingestion" / "jail_bookings.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--county", default="", help="comma-separated slugs (default: all disabled)")
    ap.add_argument("--all", action="store_true", help="probe enabled sources too")
    ap.add_argument("--timeout", type=int, default=150, help="seconds per county")
    args = ap.parse_args()

    mod = load_module()
    tracked = mod.TRACKED_SOURCES
    supported = mod.SUPPORTED_ADAPTERS

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    enabled = dict(
        conn.execute("SELECT county_slug, COALESCE(is_enabled,1) FROM jail_booking_sources").fetchall()
    )
    conn.close()

    if args.county:
        slugs = [s.strip() for s in args.county.split(",") if s.strip()]
    elif args.all:
        slugs = sorted(tracked)
    else:
        slugs = sorted(k for k in tracked if enabled.get(k) == 0)

    # Slugs whose registered URL belongs to a same-named county in another
    # state (verified 2026-12). They still "produce records" but the rows are
    # not Montana data, so never report them as a coverage win.
    KNOWN_WRONG_STATE = {"garfield", "carter", "prairie", "deer-lodge"}
    skipped = [s for s in slugs if s in KNOWN_WRONG_STATE and not args.county]
    if skipped:
        print(f"skipping wrong-state sources: {', '.join(skipped)}\n", flush=True)
        slugs = [s for s in slugs if s not in KNOWN_WRONG_STATE]

    signal.signal(signal.SIGALRM, _alarm)
    results = []
    print(f"probing {len(slugs)} counties (timeout {args.timeout}s each)\n", flush=True)
    print(f"{'county':16s} {'recs':>5s} {'secs':>6s}  detail", flush=True)
    print("-" * 78, flush=True)

    for slug in slugs:
        meta = tracked.get(slug)
        if not meta:
            print(f"{slug:16s} {'-':>5s} {'-':>6s}  not in TRACKED_SOURCES", flush=True)
            continue
        if slug not in supported:
            print(f"{slug:16s} {'-':>5s} {'-':>6s}  NO ADAPTER (needs new code)", flush=True)
            results.append({"county": slug, "records": None, "error": "no adapter"})
            continue

        url = (meta.get("roster_url") or "").strip()
        if not url:
            print(f"{slug:16s} {'-':>5s} {'-':>6s}  no roster_url", flush=True)
            results.append({"county": slug, "records": None, "error": "no roster_url"})
            continue

        row = {"county_slug": slug, "county_name": meta.get("county_name") or slug, "roster_url": url}
        started = time.time()
        signal.alarm(args.timeout)
        try:
            recs = mod._fetch_records_for_source(row, url)
            elapsed = time.time() - started
            n = len(recs or [])
            sample = ""
            if n:
                r0 = recs[0]
                sample = f"e.g. {getattr(r0, 'person_name', '?')} | {str(getattr(r0, 'charges_summary', ''))[:40]}"
            detail = sample if n else "fetched 0 rows"
            print(f"{slug:16s} {n:>5d} {elapsed:>6.1f}  {detail}", flush=True)
            results.append({
                "county": slug, "records": n, "seconds": round(elapsed, 1),
                "enabled_in_db": bool(enabled.get(slug)), "roster_url": url,
                "sample": sample or None,
            })
        except _Timeout:
            elapsed = time.time() - started
            print(f"{slug:16s} {'?':>5s} {elapsed:>6.1f}  TIMEOUT after {args.timeout}s", flush=True)
            results.append({"county": slug, "records": None, "seconds": round(elapsed, 1),
                            "error": f"timeout>{args.timeout}s", "roster_url": url})
        except Exception as exc:
            elapsed = time.time() - started
            msg = f"{type(exc).__name__}: {exc}".replace("\n", " ")[:90]
            print(f"{slug:16s} {'0':>5s} {elapsed:>6.1f}  {msg}", flush=True)
            results.append({"county": slug, "records": 0, "seconds": round(elapsed, 1),
                            "error": msg, "roster_url": url,
                            "traceback": traceback.format_exc()[-800:]})
        finally:
            signal.alarm(0)

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps({"probed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                    "results": results}, indent=2), encoding="utf-8")

    productive = [r for r in results if (r.get("records") or 0) > 0]
    print(f"\nSUMMARY: {len(productive)} would yield records if enabled, "
          f"{len([r for r in results if r.get('records') == 0])} reachable-but-empty, "
          f"{len([r for r in results if r.get('records') is None])} errored/timeout", flush=True)
    print(f"json: {OUT_PATH}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
