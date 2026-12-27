"""Montana crime data observatory.

The observatory deliberately keeps three source layers separate:

* FBI CDE MTIBRS/NIBRS county-year and agency-month statistics (historical,
  agency-reported, including a residual ``NOT SPECIFIED`` geography).
* Montana blotter records ingested from public feeds (recent, incident-level).
* MHP crash incidents from the CAD/feed (recent, traffic events).

They can be compared by county and population, but they are not additive and
are not a single crime count.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

NOT_SPECIFIED = "NOT SPECIFIED"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_county(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text == "LEWIS & CLARK":
        return "LEWIS AND CLARK"
    return text or "UNKNOWN"


def _count(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> int:
    row = conn.execute(sql, tuple(params)).fetchone()
    return int(row[0] or 0) if row is not None else 0


def _rows(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    return list(conn.execute(sql, tuple(params)).fetchall())


def _rate(numerator: int, denominator: int | None) -> float | None:
    if not denominator:
        return None
    return round(numerator * 100000.0 / denominator, 1)


def _span(conn: sqlite3.Connection, table: str, date_column: str) -> tuple[str | None, str | None]:
    row = conn.execute(
        f"SELECT MIN({date_column}) AS start, MAX({date_column}) AS end FROM {table}"
    ).fetchone()
    return (row["start"] if row else None, row["end"] if row else None)


def build_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    """Build source totals, coverage counts, and the historical FBI series."""
    latest_year_row = conn.execute(
        "SELECT MAX(year) AS latest FROM crime_stats_county_year"
    ).fetchone()
    latest_year = int(latest_year_row["latest"]) if latest_year_row and latest_year_row["latest"] else None

    fbi_counties = _count(
        conn,
        "SELECT COUNT(DISTINCT county) FROM crime_stats_county_year WHERE county != ?",
        (NOT_SPECIFIED,),
    )
    fbi_geographies = _count(conn, "SELECT COUNT(DISTINCT county) FROM crime_stats_county_year")
    residual_rows = _count(
        conn, "SELECT COUNT(*) FROM crime_stats_county_year WHERE county = ?", (NOT_SPECIFIED,)
    )

    by_year_class: list[dict[str, Any]] = []
    for row in _rows(
        conn,
        """
        SELECT year, offense_class, SUM(offenses) AS offenses, SUM(clearances) AS clearances
        FROM crime_stats_county_year
        WHERE county != ?
        GROUP BY year, offense_class
        ORDER BY year, offense_class
        """,
        (NOT_SPECIFIED,),
    ):
        by_year_class.append(
            {
                "year": int(row["year"]),
                "offense_class": row["offense_class"],
                "offenses": int(row["offenses"] or 0),
                "clearances": int(row["clearances"] or 0),
            }
        )

    by_year: list[dict[str, Any]] = []
    for row in _rows(
        conn,
        """
        SELECT year,
               SUM(CASE WHEN offense_class = 'property' THEN offenses ELSE 0 END) AS property,
               SUM(CASE WHEN offense_class = 'violent' THEN offenses ELSE 0 END) AS violent,
               SUM(offenses) AS total,
               SUM(clearances) AS clearances
        FROM crime_stats_county_year
        WHERE county != ?
        GROUP BY year
        ORDER BY year
        """,
        (NOT_SPECIFIED,),
    ):
        by_year.append(
            {
                "year": int(row["year"]),
                "property": int(row["property"] or 0),
                "violent": int(row["violent"] or 0),
                "total": int(row["total"] or 0),
                "clearances": int(row["clearances"] or 0),
            }
        )

    agency_count = _count(conn, "SELECT COUNT(DISTINCT ori) FROM crime_stats_agency_month")
    agency_month_rows = _count(conn, "SELECT COUNT(*) FROM crime_stats_agency_month")
    agency_counties = _count(
        conn, "SELECT COUNT(DISTINCT county) FROM crime_stats_agency_month"
    )

    records_total = _count(conn, "SELECT COUNT(*) FROM records")
    crash_total = _count(conn, "SELECT COUNT(*) FROM crash_incidents")
    record_start, record_end = _span(conn, "records", "date")
    crash_start, crash_end = _span(conn, "crash_incidents", "occurred_at")
    record_counties = _count(
        conn, "SELECT COUNT(DISTINCT county) FROM records WHERE county IS NOT NULL AND trim(county) <> ''"
    )
    crash_counties = _count(
        conn, "SELECT COUNT(DISTINCT county) FROM crash_incidents WHERE county IS NOT NULL AND trim(county) <> ''"
    )
    population_count = _count(conn, "SELECT COUNT(*) FROM county_population")

    return {
        "generated_at": _now_iso(),
        "fbi": {
            "latest_year": latest_year,
            "years": [min((row["year"] for row in by_year), default=latest_year), max((row["year"] for row in by_year), default=latest_year)]
            if by_year
            else [latest_year, latest_year],
            "counties": fbi_counties,
            "geographies": fbi_geographies,
            "not_specified_rows": residual_rows,
            "agency_count": agency_count,
            "agency_month_rows": agency_month_rows,
            "agency_counties": agency_counties,
            "by_year": by_year,
            "by_year_class": by_year_class,
            "offenses_total": sum(row["total"] for row in by_year),
            "clearances_total": sum(row["clearances"] for row in by_year),
        },
        "blotter": {
            "rows": records_total,
            "start": record_start,
            "end": record_end,
            "counties": record_counties,
        },
        "crashes": {
            "rows": crash_total,
            "start": crash_start,
            "end": crash_end,
            "counties": crash_counties,
        },
        "population": {"counties": population_count},
    }


def build_county_rows(conn: sqlite3.Connection, limit: int = 0) -> list[dict[str, Any]]:
    """One row per Census county, with separate historical and recent counts."""
    latest_year_row = conn.execute(
        "SELECT MAX(year) AS latest FROM crime_stats_county_year"
    ).fetchone()
    latest_year = int(latest_year_row["latest"]) if latest_year_row and latest_year_row["latest"] else 0

    fbi: dict[str, dict[str, int]] = {}
    for row in _rows(
        conn,
        """
        SELECT county, year, offense_class, offenses, clearances, agency_count
        FROM crime_stats_county_year
        WHERE county != ?
        """,
        (NOT_SPECIFIED,),
    ):
        county = _normalize_county(row["county"])
        bucket = fbi.setdefault(
            county,
            {"property_2025": 0, "violent_2025": 0, "total_10y": 0, "agencies": 0},
        )
        if int(row["year"]) == latest_year:
            if row["offense_class"] == "property":
                bucket["property_2025"] += int(row["offenses"] or 0)
            elif row["offense_class"] == "violent":
                bucket["violent_2025"] += int(row["offenses"] or 0)
        bucket["total_10y"] += int(row["offenses"] or 0)
        bucket["agencies"] = max(bucket["agencies"], int(row["agency_count"] or 0))

    record_counts = {
        _normalize_county(row["county"]): int(row["n"] or 0)
        for row in _rows(
            conn,
            "SELECT county, COUNT(*) AS n FROM records WHERE county IS NOT NULL AND trim(county) <> '' GROUP BY county",
        )
    }
    crash_counts = {
        _normalize_county(row["county"]): int(row["n"] or 0)
        for row in _rows(
            conn,
            "SELECT county, COUNT(*) AS n FROM crash_incidents WHERE county IS NOT NULL AND trim(county) <> '' GROUP BY county",
        )
    }

    rows: list[dict[str, Any]] = []
    for pop in _rows(conn, "SELECT county, population_2020, population_2024 FROM county_population"):
        county = _normalize_county(pop["county"])
        stats = fbi.get(county, {"property_2025": 0, "violent_2025": 0, "total_10y": 0, "agencies": 0})
        records = int(record_counts.get(county, 0))
        crashes = int(crash_counts.get(county, 0))
        population_2024 = int(pop["population_2024"] or 0)
        rows.append(
            {
                "county": county.title(),
                "population_2020": int(pop["population_2020"] or 0),
                "population_2024": population_2024,
                "fbi_2025_property": int(stats["property_2025"]),
                "fbi_2025_violent": int(stats["violent_2025"]),
                "fbi_2025_total": int(stats["property_2025"] + stats["violent_2025"]),
                "fbi_10y_total": int(stats["total_10y"]),
                "fbi_agencies": int(stats["agencies"]),
                "blotter_records": records,
                "mhp_crashes": crashes,
                "records_per_100k": _rate(records, population_2024),
                "crashes_per_100k": _rate(crashes, population_2024),
                "data_note": "FBI counts are historical agency-reported data; blotter/crash counts are recent ingestion and are not additive.",
            }
        )

    rows.sort(
        key=lambda row: (
            -row["fbi_2025_total"],
            -(row["blotter_records"] + row["mhp_crashes"]),
            row["county"],
        )
    )
    if limit > 0:
        rows = rows[:limit]
    return rows


def build_quality(conn: sqlite3.Connection) -> list[dict[str, str]]:
    """Data-quality and coverage notes, with explicit zero/missing caveats."""
    records_total = _count(conn, "SELECT COUNT(*) FROM records")
    null_charge = _count(
        conn,
        "SELECT COUNT(*) FROM records WHERE charge_category IS NULL OR trim(charge_category) = ''",
    )
    duplicate_cfs = _count(
        conn,
        """
        SELECT COUNT(*) FROM (
            SELECT cfs_number FROM records
            WHERE cfs_number IS NOT NULL AND trim(cfs_number) <> ''
            GROUP BY cfs_number HAVING COUNT(*) > 1
        )
        """,
    )
    crash_total = _count(conn, "SELECT COUNT(*) FROM crash_incidents")
    missing_coords = _count(
        conn, "SELECT COUNT(*) FROM crash_incidents WHERE lat IS NULL OR lon IS NULL"
    )
    unknown_severity = _count(
        conn,
        "SELECT COUNT(*) FROM crash_incidents WHERE severity IS NULL OR trim(severity) = '' OR lower(severity) = 'unknown'",
    )
    population_rows = _count(conn, "SELECT COUNT(*) FROM county_population")
    residual_rows = _count(
        conn, "SELECT COUNT(*) FROM crime_stats_county_year WHERE county = ?", (NOT_SPECIFIED,)
    )
    record_start, record_end = _span(conn, "records", "date")
    crash_start, crash_end = _span(conn, "crash_incidents", "occurred_at")

    def share(count: int, total: int) -> float:
        return round(count / total * 100, 1) if total else 0.0

    return [
        {
            "metric": f"{NOT_SPECIFIED} FBI rows",
            "value": f"{residual_rows:,}",
            "note": "Agency-reported rows with no county assignment. They are shown separately and are not allocated to any Montana county.",
        },
        {
            "metric": "Blotter records without a charge category",
            "value": f"{null_charge:,} of {records_total:,} ({share(null_charge, records_total):.1f}%)",
            "note": "The parser leaves charge_category null when no crosswalk match is available. These rows remain public records, but they are not offense categories.",
        },
        {
            "metric": "Duplicate CFS numbers",
            "value": f"{duplicate_cfs:,} number(s) used by more than one record",
            "note": "Counts are distinct CFS numbers, not duplicate rows. Some source PDFs reuse or sequence CFS values across agencies.",
        },
        {
            "metric": "MHP crashes missing coordinates",
            "value": f"{missing_coords:,} of {crash_total:,}",
            "note": "The MHP feed is expected to include coordinates for every crash. A missing coordinate is a feed quality issue, not evidence of no crash.",
        },
        {
            "metric": "MHP crashes with unknown severity",
            "value": f"{unknown_severity:,} of {crash_total:,} ({share(unknown_severity, crash_total):.1f}%)",
            "note": "Unknown severity means the feed did not provide a severity; it does not mean the crash was minor.",
        },
        {
            "metric": "Counties with 2024 population data",
            "value": f"{population_rows:,} of 56",
            "note": "U.S. Census Bureau Vintage 2024 county estimates. Rates are crude, not age-adjusted, and are not a crime-rate measure.",
        },
        {
            "metric": "Blotter date range",
            "value": f"{record_start or '—'} through {record_end or '—'}",
            "note": "Recent public-records ingestion. This is not the historical FBI series.",
        },
        {
            "metric": "MHP crash date range",
            "value": f"{crash_start or '—'} through {crash_end or '—'}",
            "note": "Recent CAD/feed crashes. This is not the historical FBI series.",
        },
    ]


def build_observatory(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "summary": build_summary(conn),
        "counties": build_county_rows(conn),
        "quality": build_quality(conn),
    }
