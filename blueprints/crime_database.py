from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from flask import Blueprint, Response, jsonify, render_template, request

from db import get_db
from services.api.auth import require_api_key
from services.crime_database.observatory import build_county_rows, build_observatory

ANON_QUOTA = {"window_seconds": 86400, "max_requests": 1000}
RECENT_LIMIT = 50

_COUNTY_NORMALIZE_SQL = (
    "CASE WHEN upper(trim(county)) = 'LEWIS & CLARK' "
    "THEN 'LEWIS AND CLARK' "
    "ELSE COALESCE(NULLIF(upper(trim(county)), ''), 'UNKNOWN') END"
)


def _connect() -> sqlite3.Connection:
    conn = get_db()
    conn.row_factory = sqlite3.Row
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _count(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> int:
    row = conn.execute(sql, tuple(params)).fetchone()
    return int(row[0] or 0) if row is not None else 0


def _rows(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict]:
    return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]


def _safe_county(value: Any) -> str:
    return str(value or "UNKNOWN").strip().upper()


def _month_range(start: str, end: str) -> list[str]:
    """Return YYYY-MM labels from start through end, inclusive."""
    if not start or not end:
        return []
    start_dt = datetime.strptime(start[:7], "%Y-%m")
    end_dt = datetime.strptime(end[:7], "%Y-%m")
    if end_dt < start_dt:
        return []
    out: list[str] = []
    current = start_dt
    while current <= end_dt:
        out.append(current.strftime("%Y-%m"))
        current += timedelta(days=32)
        current = current.replace(day=1)
    return out


def _county_rows(conn: sqlite3.Connection, limit: int = 0) -> list[dict]:
    limit_sql = "LIMIT ?" if limit > 0 else ""
    params: tuple[Any, ...] = (limit,) if limit > 0 else ()
    rows = _rows(
        conn,
        f"""
        SELECT
            c.county,
            c.records,
            c.crashes,
            c.total,
            p.population_2020,
            p.population_2024,
            CASE WHEN p.population_2024 > 0
                 THEN ROUND(c.records * 100000.0 / p.population_2024, 1) END AS records_per_100k,
            CASE WHEN p.population_2024 > 0
                 THEN ROUND(c.crashes * 100000.0 / p.population_2024, 1) END AS crashes_per_100k
        FROM (
            SELECT
                {_COUNTY_NORMALIZE_SQL} AS county,
                SUM(CASE WHEN source = 'records' THEN 1 ELSE 0 END) AS records,
                SUM(CASE WHEN source = 'crashes' THEN 1 ELSE 0 END) AS crashes,
                SUM(CASE WHEN source = 'records' THEN 1 ELSE 0 END)
                + SUM(CASE WHEN source = 'crashes' THEN 1 ELSE 0 END) AS total
            FROM (
                SELECT county, 'records' AS source FROM records
                UNION ALL
                SELECT county, 'crashes' AS source FROM crash_incidents
            )
            GROUP BY {_COUNTY_NORMALIZE_SQL}
        ) c
        LEFT JOIN county_population p ON p.county = c.county
        ORDER BY c.total DESC, c.county
        {limit_sql}
        """,
        params,
    )
    for row in rows:
        row["total"] = int(row["records"] or 0) + int(row["crashes"] or 0)
    return rows


def _monthly_rows(conn: sqlite3.Connection) -> list[dict]:
    record_rows = {
        str(row["month"]): int(row["n"] or 0)
        for row in _rows(
            conn,
            "SELECT substr(date, 1, 7) AS month, COUNT(*) AS n "
            "FROM records GROUP BY month",
        )
    }
    crash_rows = {
        str(row["month"]): int(row["n"] or 0)
        for row in _rows(
            conn,
            "SELECT substr(occurred_at, 1, 7) AS month, COUNT(*) AS n "
            "FROM crash_incidents GROUP BY month",
        )
    }
    months = _month_range(min(record_rows or ["2026-01"]), max(crash_rows or ["2026-12"]))
    # If one source predates the other, show the full span from the earliest
    # reported month to the latest reported month rather than hiding zero months.
    all_months = sorted(set(record_rows) | set(crash_rows))
    if all_months:
        months = _month_range(all_months[0], all_months[-1])
    return [
        {"month": month, "records": int(record_rows.get(month, 0)),
         "crashes": int(crash_rows.get(month, 0))}
        for month in months
    ]


def _quality_rows(conn: sqlite3.Connection) -> list[dict]:
    records_total = _count(conn, "SELECT COUNT(*) FROM records")
    null_charge = _count(
        conn,
        "SELECT COUNT(*) FROM records "
        "WHERE charge_category IS NULL OR trim(charge_category) = ''",
    )
    duplicate_cfs = _count(
        conn,
        "SELECT COUNT(*) FROM ("
        "  SELECT cfs_number FROM records "
        "  WHERE cfs_number IS NOT NULL AND trim(cfs_number) <> '' "
        "  GROUP BY cfs_number HAVING COUNT(*) > 1"
        ")",
    )
    crash_total = _count(conn, "SELECT COUNT(*) FROM crash_incidents")
    missing_coords = _count(
        conn,
        "SELECT COUNT(*) FROM crash_incidents "
        "WHERE lat IS NULL OR lon IS NULL",
    )
    unknown_severity = _count(
        conn,
        "SELECT COUNT(*) FROM crash_incidents "
        "WHERE severity IS NULL OR trim(severity) = '' OR lower(severity) = 'unknown'",
    )
    injury_columns = _count(
        conn,
        "SELECT COUNT(*) FROM crash_incidents "
        "WHERE injuries IS NOT NULL OR fatalities IS NOT NULL",
    )
    population_rows = _count(conn, "SELECT COUNT(*) FROM county_population")
    records_span = _rows(
        conn, "SELECT MIN(date) AS start, MAX(date) AS end FROM records"
    )
    crash_span = _rows(
        conn, "SELECT MIN(occurred_at) AS start, MAX(occurred_at) AS end FROM crash_incidents"
    )
    records_start = records_span[0]["start"] if records_span else None
    records_end = records_span[0]["end"] if records_span else None
    crash_start = crash_span[0]["start"] if crash_span else None
    crash_end = crash_span[0]["end"] if crash_span else None

    def share(count: int, total: int) -> float:
        return round(count / total * 100, 1) if total else 0.0

    return [
        {
            "metric": "Blotter records without a charge category",
            "value": f"{null_charge:,} of {records_total:,} ({share(null_charge, records_total):.1f}%)",
            "note": "The parser leaves charge_category null when no MCA/NIBRS crosswalk match is available. "
                    "These rows remain public blotter records, but they are not offense categories.",
        },
        {
            "metric": "Duplicate CFS numbers",
            "value": f"{duplicate_cfs:,} number(s) used by more than one record",
            "note": "Counts are distinct CFS numbers, not duplicate rows. Some source PDFs reuse or "
                    "sequence CFS values across agencies.",
        },
        {
            "metric": "MHP crashes missing coordinates",
            "value": f"{missing_coords:,} of {crash_total:,}",
            "note": "The MHP CAD feed includes lat/lon for every current row.",
        },
        {
            "metric": "MHP crashes with unknown severity",
            "value": f"{unknown_severity:,} of {crash_total:,} ({share(unknown_severity, crash_total):.1f}%)",
            "note": "The CAD feed uses severity as the injury/fatality signal; "
                    "injuries and fatalities columns are not populated.",
        },
        {
            "metric": "MHP rows with injury/fatality counts populated",
            "value": f"{injury_columns:,}",
            "note": "The current feed does not populate injuries/fatalities. "
                    "Use the severity field and do not infer counts from it.",
        },
        {
            "metric": "Counties with 2024 population data",
            "value": f"{population_rows:,} of 56",
            "note": "Census Bureau Vintage 2024 county estimates; used for crude per-100k rates. "
                    "Rates are not age-adjusted and are not a homicide or crime-rate measure.",
        },
        {
            "metric": "Blotter date range",
            "value": f"{records_start or '—'} through {records_end or '—'}",
            "note": "Recent county ingestion only; this is not a statewide historical series.",
        },
        {
            "metric": "MHP crash date range",
            "value": f"{crash_start or '—'} through {crash_end or '—'}",
            "note": "MHP CAD historical window; status is historical for the current snapshot.",
        },
    ]


def _distinct_county_count(conn: sqlite3.Connection, table: str) -> int:
    return _count(
        conn,
        f"SELECT COUNT(DISTINCT {_COUNTY_NORMALIZE_SQL}) FROM {table}",
    )


def _overview(conn: sqlite3.Connection) -> dict:
    records_total = _count(conn, "SELECT COUNT(*) FROM records")
    crash_total = _count(conn, "SELECT COUNT(*) FROM crash_incidents")
    record_counties = _distinct_county_count(conn, "records")
    crash_counties = _distinct_county_count(conn, "crash_incidents")
    county_rows = _county_rows(conn)
    record_span = _rows(conn, "SELECT MIN(date) AS start, MAX(date) AS end FROM records")
    crash_span = _rows(
        conn, "SELECT MIN(occurred_at) AS start, MAX(occurred_at) AS end FROM crash_incidents"
    )
    record_span = record_span[0] if record_span else {"start": None, "end": None}
    crash_span = crash_span[0] if crash_span else {"start": None, "end": None}

    severity_rows = _rows(
        conn,
        "SELECT severity, COUNT(*) AS n FROM crash_incidents "
        "GROUP BY severity ORDER BY n DESC, severity",
    )
    category_rows = _rows(
        conn,
        "SELECT COALESCE(NULLIF(trim(charge_category), ''), 'unclassified') AS category, "
        "COUNT(*) AS n FROM records GROUP BY category ORDER BY n DESC",
    )
    monthly = _monthly_rows(conn)
    quality = _quality_rows(conn)

    datasets = [
        {
            "key": "blotter_records",
            "label": "Blotter records",
            "source": "County blotter PDFs and calls-for-service feeds",
            "counties": record_counties,
            "date_from": record_span["start"],
            "date_to": record_span["end"],
            "rows": records_total,
            "note": "Recent ingestion window only. This is not a statewide historical series; "
                    "coverage is limited to the counties whose feeds are currently active.",
            "kind": "records",
        },
        {
            "key": "crash_incidents",
            "label": "MHP crash incidents",
            "source": "Montana Highway Patrol CAD",
            "counties": crash_counties,
            "date_from": crash_span["start"],
            "date_to": crash_span["end"],
            "rows": crash_total,
            "note": "CAD historical window. Severity is the available injury/fatality signal; "
                    "the feed does not populate separate injury/fatality counts.",
            "kind": "crashes",
        },
    ]

    recent_records = _rows(
        conn,
        """
        SELECT date, time, county, incident_type, agency_name
        FROM records
        ORDER BY date DESC, time DESC, id DESC
        LIMIT ?
        """,
        (RECENT_LIMIT,),
    )
    recent_crashes = _rows(
        conn,
        """
        SELECT occurred_at, county, incident_type, severity,
               highway, mile_marker, nearest_city
        FROM crash_incidents
        ORDER BY occurred_at DESC
        LIMIT ?
        """,
        (RECENT_LIMIT,),
    )

    return {
        "generated_at": _now_iso(),
        "totals": {
            "records": records_total,
            "crashes": crash_total,
            "combined_rows": records_total + crash_total,
            "combined_counties": len(county_rows),
            "record_counties": record_counties,
            "crash_counties": crash_counties,
        },
        "datasets": datasets,
        "monthly": monthly,
        "counties": county_rows,
        "severity": [
            {"severity": str(row["severity"] or "unknown"), "count": int(row["n"] or 0)}
            for row in severity_rows
        ],
        "categories": [
            {"category": str(row["category"] or "unclassified"), "count": int(row["n"] or 0)}
            for row in category_rows
        ],
        "quality": quality,
        "recent_records": recent_records,
        "recent_crashes": recent_crashes,
    }


def _incident_rows(conn: sqlite3.Connection, source: str, limit: int, offset: int,
                  county: str = "") -> tuple[list[dict], int]:
    where = ""
    params: list[Any] = []
    if county:
        where = f" WHERE {_COUNTY_NORMALIZE_SQL} = ?"
        params.append(county.upper())

    if source == "records":
        total = _count(conn, "SELECT COUNT(*) FROM records" + where, params)
        rows = _rows(
            conn,
            "SELECT date, time, "
            f"{_COUNTY_NORMALIZE_SQL} AS county, incident_type, agency_name "
            "FROM records" + where +
            " ORDER BY date DESC, time DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
    else:
        total = _count(conn, "SELECT COUNT(*) FROM crash_incidents" + where, params)
        rows = _rows(
            conn,
            "SELECT occurred_at, "
            f"{_COUNTY_NORMALIZE_SQL} AS county, incident_type, severity, "
            "highway, mile_marker, nearest_city "
            "FROM crash_incidents" + where +
            " ORDER BY occurred_at DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
    return rows, total


def register_crime_database_blueprint(app, get_db=get_db):
    bp = Blueprint("crime_database", __name__)

    @bp.route("/crime-database")
    def crime_database_page():
        conn = _connect()
        try:
            data = _overview(conn)
        finally:
            conn.close()
        return render_template("crime_database.html", data=data)

    @bp.route("/montana-observatory")
    def montana_observatory_page():
        conn = _connect()
        try:
            data = build_observatory(conn)
        finally:
            conn.close()
        return render_template("montana_observatory.html", data=data)

    @bp.route("/api/montana-observatory/summary")
    @require_api_key(allow_anonymous=True, anonymous_quota=ANON_QUOTA)
    def api_montana_observatory_summary():
        conn = _connect()
        try:
            return jsonify(build_observatory(conn)["summary"])
        finally:
            conn.close()

    @bp.route("/api/montana-observatory/counties")
    @require_api_key(allow_anonymous=True, anonymous_quota=ANON_QUOTA)
    def api_montana_observatory_counties():
        conn = _connect()
        try:
            return jsonify({"counties": build_county_rows(conn), "generated_at": _now_iso()})
        finally:
            conn.close()

    @bp.route("/api/montana-observatory/export.csv")
    @require_api_key(allow_anonymous=True, anonymous_quota=ANON_QUOTA)
    def api_montana_observatory_export_csv():
        conn = _connect()
        try:
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow([
                "county",
                "population_2020",
                "population_2024",
                "fbi_2025_property",
                "fbi_2025_violent",
                "fbi_2025_total",
                "fbi_10y_total",
                "fbi_agencies",
                "blotter_records",
                "mhp_crashes",
                "records_per_100k",
                "crashes_per_100k",
                "data_note",
            ])
            for row in build_county_rows(conn):
                writer.writerow([
                    row["county"], row["population_2020"], row["population_2024"],
                    row["fbi_2025_property"], row["fbi_2025_violent"], row["fbi_2025_total"],
                    row["fbi_10y_total"], row["fbi_agencies"], row["blotter_records"],
                    row["mhp_crashes"],
                    "" if row["records_per_100k"] is None else row["records_per_100k"],
                    "" if row["crashes_per_100k"] is None else row["crashes_per_100k"],
                    row["data_note"],
                ])
            return Response(
                buffer.getvalue(),
                mimetype="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="montana-crime-observatory-counties.csv"'},
            )
        finally:
            conn.close()

    @bp.route("/api/crime-database/overview")
    @require_api_key(allow_anonymous=True, anonymous_quota=ANON_QUOTA)
    def api_crime_database_overview():
        conn = _connect()
        try:
            return jsonify(_overview(conn))
        finally:
            conn.close()

    @bp.route("/api/crime-database/counties")
    @require_api_key(allow_anonymous=True, anonymous_quota=ANON_QUOTA)
    def api_crime_database_counties():
        conn = _connect()
        try:
            return jsonify({"counties": _county_rows(conn), "generated_at": _now_iso()})
        finally:
            conn.close()

    @bp.route("/api/crime-database/monthly")
    @require_api_key(allow_anonymous=True, anonymous_quota=ANON_QUOTA)
    def api_crime_database_monthly():
        conn = _connect()
        try:
            return jsonify({"monthly": _monthly_rows(conn), "generated_at": _now_iso()})
        finally:
            conn.close()

    @bp.route("/api/crime-database/incidents")
    @require_api_key(allow_anonymous=True, anonymous_quota=ANON_QUOTA)
    def api_crime_database_incidents():
        source = (request.args.get("source") or "records").strip().lower()
        if source not in {"records", "crashes"}:
            return jsonify({"error": "source must be 'records' or 'crashes'"}), 400
        try:
            limit = max(1, min(200, int(request.args.get("limit", 50))))
            offset = max(0, int(request.args.get("offset", 0)))
        except ValueError:
            return jsonify({"error": "limit and offset must be integers"}), 400
        county = (request.args.get("county") or "").strip().upper()[:80]
        conn = _connect()
        try:
            rows, total = _incident_rows(conn, source, limit, offset, county)
        finally:
            conn.close()
        return jsonify({
            "source": source,
            "county": county or None,
            "limit": limit,
            "offset": offset,
            "total": total,
            "rows": rows,
        })

    @bp.route("/api/crime-database/export.csv")
    @require_api_key(allow_anonymous=True, anonymous_quota=ANON_QUOTA)
    def api_crime_database_export_csv():
        fmt = (request.args.get("format") or "counties").strip().lower()
        conn = _connect()
        try:
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            if fmt == "monthly":
                writer.writerow(["month", "records", "crashes"])
                for row in _monthly_rows(conn):
                    writer.writerow([row["month"], row["records"], row["crashes"]])
                filename = "montana-crime-monthly.csv"
            elif fmt == "incidents":
                writer.writerow([
                    "source", "date", "county", "incident_type", "severity",
                    "highway", "mile_marker", "nearest_city", "agency_name",
                ])
                for row in _rows(
                    conn,
                    "SELECT 'records' AS source, date AS date, county, incident_type, "
                    "'' AS severity, '' AS highway, '' AS mile_marker, "
                    "'' AS nearest_city, agency_name "
                    "FROM records UNION ALL "
                    "SELECT 'crashes' AS source, occurred_at AS date, county, incident_type, "
                    "severity, highway, mile_marker, nearest_city, '' AS agency_name "
                    "FROM crash_incidents ORDER BY date DESC LIMIT 5000",
                ):
                    writer.writerow([
                        row["source"], row["date"], row["county"], row["incident_type"],
                        row["severity"], row["highway"], row["mile_marker"],
                        row["nearest_city"], row["agency_name"],
                    ])
                filename = "montana-crime-incidents.csv"
            else:
                writer.writerow([
                    "county", "records", "crashes", "total",
                    "population_2020", "population_2024",
                    "records_per_100k", "crashes_per_100k",
                ])
                for row in _county_rows(conn):
                    writer.writerow([
                        row["county"], row["records"], row["crashes"], row["total"],
                        row.get("population_2020"), row.get("population_2024"),
                        row.get("records_per_100k"), row.get("crashes_per_100k"),
                    ])
                filename = "montana-crime-counties.csv"
        finally:
            conn.close()

        return Response(
            buffer.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    app.register_blueprint(bp)
    return bp