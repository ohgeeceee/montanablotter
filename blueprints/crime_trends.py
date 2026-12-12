from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone

from flask import Blueprint, jsonify, render_template, request

from core.schema_guard import schema_bootstrap_once
from db import get_db

logger = logging.getLogger(__name__)

YEARS_MIN = 2016
YEARS_MAX = 2025
CLASSES = ("violent", "property")
EXCLUDED_COUNTIES = {"NOT SPECIFIED"}


@schema_bootstrap_once
def _ensure_crime_stats_schema(conn: sqlite3.Connection) -> None:
    from services.ingestion.fetchers.fbi_cde import SCHEMA
    conn.executescript(SCHEMA)
    conn.commit()


def register_crime_trends_blueprint(app, get_db=get_db):
    bp = Blueprint("crime_trends", __name__)

    def _connect() -> sqlite3.Connection:
        conn = get_db()
        conn.row_factory = sqlite3.Row
        return conn

    def _rate(clearances: int, offenses: int):
        if offenses <= 0:
            return None
        return round(min(100.0, clearances / offenses * 100.0), 1)

    def _row_to_dict(row) -> dict:
        offenses = int(row["offenses"] or 0)
        clearances = int(row["clearances"] or 0)
        return {
            "year": int(row["year"]),
            "offenses": offenses,
            "clearances": clearances,
            "clearance_rate": _rate(clearances, offenses),
            "clearance_rate_capped": bool(offenses > 0 and clearances > offenses),
            "agency_count": int(row["agency_count"] or 0),
        }

    def _series(conn: sqlite3.Connection, county: str, offense: str,
                start: int = YEARS_MIN, end: int = YEARS_MAX) -> list[dict]:
        if offense not in ("all", *CLASSES):
            offense = "all"
        if offense == "all":
            rows = conn.execute(
                """
                SELECT year, SUM(offenses) AS offenses, SUM(clearances) AS clearances,
                       MAX(agency_count) AS agency_count
                FROM crime_stats_county_year
                WHERE county = ? AND year BETWEEN ? AND ?
                GROUP BY year
                ORDER BY year
                """,
                (county, start, end),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT year, offenses, clearances, agency_count
                FROM crime_stats_county_year
                WHERE county = ? AND offense_class = ? AND year BETWEEN ? AND ?
                ORDER BY year
                """,
                (county, offense, start, end),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def _county_list(conn: sqlite3.Connection) -> list[dict]:
        rows = conn.execute(
            """
            SELECT county,
                   MAX(year) AS latest_year,
                   SUM(CASE WHEN year = (SELECT MAX(year) FROM crime_stats_county_year c2
                                        WHERE c2.county = crime_stats_county_year.county)
                           THEN offenses ELSE 0 END) AS latest_offenses,
                   SUM(CASE WHEN year = (SELECT MAX(year) FROM crime_stats_county_year c2
                                        WHERE c2.county = crime_stats_county_year.county)
                           THEN clearances ELSE 0 END) AS latest_clearances,
                   SUM(CASE WHEN year = 2016 THEN offenses ELSE 0 END) AS first_offenses
            FROM crime_stats_county_year
            WHERE county NOT IN (?, 'NOT SPECIFIED')
            GROUP BY county
            ORDER BY county
            """,
            tuple(EXCLUDED_COUNTIES),
        ).fetchall()
        # The query above sums both offense classes; the page shows the
        # combined FBI index-crime total, which is the useful headline.
        out = []
        for r in rows:
            offenses = int(r["latest_offenses"] or 0)
            clearances = int(r["latest_clearances"] or 0)
            first = int(r["first_offenses"] or 0)
            out.append({
                "county": r["county"],
                "latest_year": int(r["latest_year"]),
                "offenses": offenses,
                "clearances": clearances,
                "clearance_rate": _rate(clearances, offenses),
                "clearance_rate_capped": bool(offenses > 0 and clearances > offenses),
                "first_year_offenses": first,
                "change_10y": (offenses - first) if first else None,
            })
        return out

    @bp.route("/crime-trends")
    def crime_trends_page():
        return render_template("crime_trends.html", years_min=YEARS_MIN, years_max=YEARS_MAX)

    @bp.route("/api/crime-trends")
    def api_crime_trends():
        county = (request.args.get("county") or "").strip().upper()
        offense = (request.args.get("offense") or "all").strip().lower()
        conn = _connect()
        try:
            counties = _county_list(conn)
            selected = None
            if county:
                series = _series(conn, county, offense)
                if series:
                    selected = {
                        "county": county,
                        "offense": offense,
                        "series": series,
                        "total_offenses": sum(s["offenses"] for s in series),
                        "total_clearances": sum(s["clearances"] for s in series),
                    }
            return jsonify({
                "source": "FBI Crime Data Explorer — MTIBRS/NIBRS",
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "years": list(range(YEARS_MIN, YEARS_MAX + 1)),
                "counties": counties,
                "selected": selected,
            })
        finally:
            conn.close()

    app.register_blueprint(bp)
    try:
        _ensure_crime_stats_schema(get_db())
    except Exception:  # pragma: no cover - startup must not take the site down
        logger.warning("could not ensure crime_stats schema at startup", exc_info=True)
    return bp