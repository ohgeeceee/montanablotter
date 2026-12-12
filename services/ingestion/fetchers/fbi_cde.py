#!/usr/bin/env python3
"""
FBI CDE / MTIBRS county crime and clearance ingest.

The FBI Crime Data Explorer (CDE) publishes the National Incident-Based
Reporting System data that Montana agencies submit to MTIBRS.  The CDE's
keyless production host serves the same summarized agency series that the
public Crime Data Explorer dashboard uses:

    GET /LATEST/agency/byStateAbbr/MT
    GET /LATEST/summarized/agency/{ori}/{offense}?from=01-YYYY&to=12-YYYY

Each summarized response carries monthly actuals for offenses and clearances
under ``offenses.actuals``.  This module aggregates those agency-month rows
up to county-year totals for the FBI violent-crime and property-crime
categories, and stores both the agency-month rows (provenance) and the
county-year rollup (what the site displays).

Use-of-force data is deliberately not handled here: MBCC's Use-of-Force
Collection is an agency submission form with no published public dataset.
See the /crime-trends page notes for the current status.

CLI:
    venv/bin/python3 scripts/ingest_fbi_cde.py \
        --start 2016 --end 2025 --delay 0.25
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import requests

_APP_ROOT = os.path.dirname(os.path.abspath(__file__))
while not os.path.isfile(os.path.join(_APP_ROOT, "config.py")):
    _parent = os.path.dirname(_APP_ROOT)
    if _parent == _APP_ROOT:
        break
    _APP_ROOT = _parent
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

import config  # noqa: E402

logger = logging.getLogger(__name__)

BASE_URL = "https://cde.ucr.cjis.gov/LATEST"
OFFENSES = {
    "violent-crime": "violent",
    "property-crime": "property",
}
OFFENSE_LABELS = {
    "violent": "Violent crime",
    "property": "Property crime",
}
DEFAULT_YEARS = (2016, 2025)
USER_AGENT = "mtblotter-fbi-cde/1.0 (+https://mtblotter.com/crime-trends)"
REQUEST_TIMEOUT = 45
CACHE_VERSION = 1


class CDEFetchError(RuntimeError):
    """Raised when the CDE endpoint returns a retryable or permanent error."""


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Cache-Control": "no-cache",
    })
    return s


def _cache_dir() -> str:
    return os.environ.get("MB_FBI_CDE_CACHE") or os.path.join(_APP_ROOT, "reports", "fbi_cde")


def _cache_path(ori: str, offense: str, start: int, end: int) -> str:
    safe_ori = re.sub(r"[^A-Za-z0-9]", "", ori)
    return os.path.join(_cache_dir(), f"{safe_ori}_{offense}_{start}_{end}_v{CACHE_VERSION}.json")


def _request_json(session: requests.Session, path: str, params: dict,
                  retries: int = 4) -> dict:
    url = f"{BASE_URL}{path}"
    last_exc: Optional[Exception] = None
    for attempt in range(retries):
        try:
            resp = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 200:
                payload = resp.json()
                if not isinstance(payload, dict):
                    raise CDEFetchError(f"unexpected JSON shape from {url}")
                return payload
            if resp.status_code in (429, 500, 502, 503, 504):
                retry_after = resp.headers.get("Retry-After")
                delay = float(retry_after) if (retry_after or "").isdigit() else (2 ** attempt)
                logger.warning("CDE %s %s -> %s; retrying in %.1fs (%s/%s)",
                               resp.status_code, url, resp.status_code, delay,
                               attempt + 1, retries)
                time.sleep(min(delay, 30))
                last_exc = CDEFetchError(f"HTTP {resp.status_code} for {url}")
                continue
            # 400/404 are permanent for this agency/offense combination.
            raise CDEFetchError(f"HTTP {resp.status_code} for {url}: {resp.text[:200]}")
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            delay = 2 ** attempt
            logger.warning("CDE transport error for %s: %s; retry in %ss", url, exc, delay)
            time.sleep(delay)
    raise CDEFetchError(f"giving up on {url}: {last_exc}")


def fetch_agencies(session: Optional[requests.Session] = None) -> dict[str, list[dict]]:
    """Return the Montana agency list: {COUNTY: [agency, ...]}."""
    session = session or _session()
    payload = _request_json(session, "/agency/byStateAbbr/MT", {})
    agencies: dict[str, list[dict]] = {}
    for county, rows in payload.items():
        if not isinstance(rows, list):
            continue
        clean = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("ori"):
                continue
            clean.append({
                "ori": str(row["ori"]),
                "agency_name": row.get("agency_name") or "",
                "agency_type": row.get("agency_type_name") or "",
                "counties": row.get("counties") or county,
                "is_nibrs": bool(row.get("is_nibrs")),
            })
        if clean:
            agencies[county.upper()] = clean
    return agencies


def fetch_summary(session: requests.Session, ori: str, offense: str,
                  start: int, end: int, use_cache: bool = True) -> dict:
    """Fetch one agency/offense summary, using the on-disk cache when possible."""
    if use_cache:
        path = _cache_path(ori, offense, start, end)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    cached = json.load(fh)
                if isinstance(cached, dict):
                    return cached
            except (OSError, ValueError):
                logger.warning("Ignoring unreadable CDE cache %s", path)

    payload = _request_json(
        session,
        f"/summarized/agency/{ori}/{offense}",
        {"from": f"01-{start}", "to": f"12-{end}"},
    )
    if use_cache:
        try:
            os.makedirs(_cache_dir(), exist_ok=True)
            tmp = _cache_path(ori, offense, start, end) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, _cache_path(ori, offense, start, end))
        except OSError:
            pass
    return payload


# ---------------------------------------------------------------------------
# Parsing / aggregation
# ---------------------------------------------------------------------------

def _norm_name(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).casefold()


def parse_actuals(payload: dict, ori: str, agency_name: str, county: str,
                  offense_class: str, fetched_at: str) -> list[dict]:
    """Flatten one summarized response into agency-month rows.

    The actuals object is keyed ``"<Agency Name> Offenses"`` and
    ``"<Agency Name> Clearances"`` with ``YYYY-MM`` keys.
    """
    actuals = (payload.get("offenses") or {}).get("actuals") or {}
    off_key = f"{agency_name} Offenses"
    clr_key = f"{agency_name} Clearances"
    if off_key not in actuals and clr_key not in actuals:
        # Some CDE deployments vary the suffix; try a normalized match once.
        target_off = _norm_name(off_key)
        target_clr = _norm_name(clr_key)
        for key in actuals:
            if _norm_name(key) == target_off:
                off_key = key
            if _norm_name(key) == target_clr:
                clr_key = key

    offense_vals = actuals.get(off_key) or {}
    clearance_vals = actuals.get(clr_key) or {}

    rows: list[dict] = []
    periods = set(offense_vals) | set(clearance_vals)
    for period in sorted(periods):
        m = re.fullmatch(r"(\d{2})-(\d{4})", str(period))
        if not m:
            continue
        month, year = int(m.group(1)), int(m.group(2))
        if not 1 <= month <= 12:
            continue
        off_raw = offense_vals.get(period)
        clr_raw = clearance_vals.get(period)
        rows.append({
            "ori": ori,
            "agency_name": agency_name,
            "county": county,
            "offense_class": offense_class,
            "year": year,
            "month": month,
            "offenses": _to_int(off_raw),
            "clearances": _to_int(clr_raw),
            "fetched_at": fetched_at,
        })
    return rows


def _to_int(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return 0


def _primary_county(raw: str) -> str:
    """Agencies normally report one county; if several, use the first."""
    return re.split(r"[;,/]", raw or "")[0].strip().upper() or "UNKNOWN"


def aggregate_county_years(agency_rows: Iterable[dict]) -> list[dict]:
    """Roll agency-month rows up to county-year-offense-class totals."""
    agg: dict[tuple[str, int, str], dict] = {}
    for row in agency_rows:
        key = (row["county"], int(row["year"]), row["offense_class"])
        bucket = agg.setdefault(key, {"county": row["county"], "year": int(row["year"]),
                                     "offense_class": row["offense_class"],
                                     "offenses": 0, "clearances": 0, "agency_count": set()})
        bucket["offenses"] += int(row.get("offenses") or 0)
        bucket["clearances"] += int(row.get("clearances") or 0)
        bucket["agency_count"].add(row["ori"])
    out = []
    for (county, year, offense_class), bucket in sorted(agg.items()):
        out.append({
            "county": county,
            "year": year,
            "offense_class": offense_class,
            "offenses": bucket["offenses"],
            "clearances": bucket["clearances"],
            "agency_count": len(bucket["agency_count"]),
        })
    return out


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS crime_stats_agency_month (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ori TEXT NOT NULL,
    agency_name TEXT NOT NULL,
    county TEXT NOT NULL,
    offense_class TEXT NOT NULL,
    year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    offenses INTEGER NOT NULL DEFAULT 0,
    clearances INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'fbi_cde',
    fetched_at TEXT NOT NULL,
    UNIQUE(ori, offense_class, year, month)
);
CREATE INDEX IF NOT EXISTS idx_crime_agency_month_county
    ON crime_stats_agency_month(county, year, offense_class);

CREATE TABLE IF NOT EXISTS crime_stats_county_year (
    county TEXT NOT NULL,
    year INTEGER NOT NULL,
    offense_class TEXT NOT NULL,
    offenses INTEGER NOT NULL DEFAULT 0,
    clearances INTEGER NOT NULL DEFAULT 0,
    agency_count INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'fbi_cde',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (county, year, offense_class)
);
CREATE INDEX IF NOT EXISTS idx_crime_county_year_county
    ON crime_stats_county_year(county, year);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def upsert_agency_month(conn: sqlite3.Connection, rows: list[dict]) -> int:
    if not rows:
        return 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.executemany(
        """
        INSERT INTO crime_stats_agency_month
            (ori, agency_name, county, offense_class, year, month,
             offenses, clearances, source, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'fbi_cde', ?)
        ON CONFLICT(ori, offense_class, year, month) DO UPDATE SET
            agency_name = excluded.agency_name,
            county = excluded.county,
            offenses = excluded.offenses,
            clearances = excluded.clearances,
            fetched_at = excluded.fetched_at
        """,
        [(r["ori"], r["agency_name"], r["county"], r["offense_class"], int(r["year"]),
          int(r["month"]), int(r["offenses"]), int(r["clearances"]), r["fetched_at"] or now)
         for r in rows],
    )
    conn.commit()
    return len(rows)


def upsert_county_year(conn: sqlite3.Connection, rows: list[dict]) -> int:
    if not rows:
        return 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.executemany(
        """
        INSERT INTO crime_stats_county_year
            (county, year, offense_class, offenses, clearances, agency_count, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 'fbi_cde', ?)
        ON CONFLICT(county, year, offense_class) DO UPDATE SET
            offenses = excluded.offenses,
            clearances = excluded.clearances,
            agency_count = excluded.agency_count,
            updated_at = excluded.updated_at
        """,
        [(r["county"], int(r["year"]), r["offense_class"], int(r["offenses"]),
          int(r["clearances"]), int(r["agency_count"]), now) for r in rows],
    )
    conn.commit()
    return len(rows)


def ingest(start: int = DEFAULT_YEARS[0], end: int = DEFAULT_YEARS[1],
           db_path: Optional[str] = None, delay: float = 0.25,
           limit: int = 0, use_cache: bool = True,
           progress: Optional[Any] = None) -> dict:
    """Fetch all Montana agency series and roll them up to county-year rows."""
    db_path = db_path or config.DB_PATH
    conn = sqlite3.connect(db_path, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        ensure_schema(conn)
        session = _session()
        agencies = fetch_agencies(session)
        if progress:
            progress(f"agency list: {sum(len(v) for v in agencies.values())} agencies in {len(agencies)} counties")

        all_rows: list[dict] = []
        failures: list[dict] = []
        fetched = 0
        attempted = 0
        for county in sorted(agencies):
            for agency in agencies[county]:
                if not agency["is_nibrs"]:
                    continue
                for offense_path, offense_class in OFFENSES.items():
                    attempted += 1
                    if limit and fetched >= limit:
                        break
                    try:
                        payload = fetch_summary(session, agency["ori"], offense_path,
                                                start, end, use_cache=use_cache)
                    except CDEFetchError as exc:
                        failures.append({"ori": agency["ori"], "offense": offense_path,
                                         "error": str(exc)})
                        logger.warning("skip %s %s: %s", agency["ori"], offense_path, exc)
                        continue
                    fetched += 1
                    county_name = _primary_county(agency["counties"])
                    rows = parse_actuals(payload, agency["ori"], agency["agency_name"],
                                         county_name, offense_class,
                                         datetime.now(timezone.utc).isoformat(timespec="seconds"))
                    all_rows.extend(rows)
                    if progress:
                        progress(f"  {county_name} {agency['agency_name']} {offense_class}: "
                                 f"{len(rows)} months")
                    if delay:
                        time.sleep(delay)
                if limit and fetched >= limit:
                    break
            if limit and fetched >= limit:
                break

        # Replace the county rollup for the requested years so stale numbers
        # cannot survive a full re-run.  Partial runs (--limit) only update
        # the rows they fetch, so a smoke test cannot wipe a full dataset.
        # A full run with any failed series also leaves the old rollup alone:
        # deleting before every fetch completes would turn a transient CDE
        # error into missing county data.
        if limit == 0 and not failures:
            years = list(range(start, end + 1))
            conn.executemany(
                "DELETE FROM crime_stats_county_year WHERE year = ? AND offense_class = ?",
                [(y, cls) for y in years for cls in OFFENSES.values()],
            )
            conn.commit()
        elif limit == 0:
            logger.warning(
                "%d series failed; keeping the existing county rollup for %d-%d",
                len(failures), start, end,
            )

        rolled = aggregate_county_years(all_rows)
        upsert_agency_month(conn, all_rows)
        upsert_county_year(conn, rolled)
        return {
            "agencies": sum(len(v) for v in agencies.values()),
            "counties": len(agencies),
            "series_fetched": fetched,
            "attempted": attempted,
            "agency_month_rows": len(all_rows),
            "county_year_rows": len(rolled),
            "failures": failures,
        }
    finally:
        conn.close()


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Ingest MTIBRS/NIBRS crime and clearance data from the FBI CDE")
    parser.add_argument("--start", type=int, default=DEFAULT_YEARS[0])
    parser.add_argument("--end", type=int, default=DEFAULT_YEARS[1])
    parser.add_argument("--db", default=config.DB_PATH)
    parser.add_argument("--delay", type=float, default=0.25, help="seconds between CDE requests")
    parser.add_argument("--limit", type=int, default=0, help="cap on successful series (0 = all)")
    parser.add_argument("--no-cache", action="store_true", help="ignore the raw-response cache")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    def progress(msg: str) -> None:
        if not args.quiet:
            print(msg, flush=True)

    try:
        result = ingest(start=args.start, end=args.end, db_path=args.db,
                        delay=args.delay, limit=args.limit, use_cache=not args.no_cache,
                        progress=progress)
    except Exception:
        logger.exception("MTIBRS/CDE ingest failed")
        return 1

    print(json.dumps({k: v for k, v in result.items() if k != "failures"}, indent=2))
    if result["failures"]:
        print(f"failures: {len(result['failures'])}", file=sys.stderr)
        for item in result["failures"][:20]:
            print(f"  {item['ori']} {item['offense']}: {item['error'][:160]}", file=sys.stderr)
    return 0 if not result["failures"] else 2


if __name__ == "__main__":
    raise SystemExit(main())