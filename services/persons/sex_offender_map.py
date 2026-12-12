"""Build a privacy-filtered GeoJSON layer of SVOR registry locations.

The public registry publishes offender addresses, but not every row is a
residential point: unknown-address, jail, pre-release, and detention records
are not useful as neighborhood points and can misrepresent a person. This
module omits those rows and strips street addresses, victim flags, and photos
from the public payload.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

NON_RESIDENTIAL_MARKERS = (
    "NO KNOWN ADDRESS",
    "CURRENT ADDRESS UNKNOWN",
    "ADDRESS UNKNOWN",
    "JAIL",
    "PRE-RELEASE",
    "DETENTION",
    "DET FACILITY",
    "CORRECTIONAL",
    "TRANSIT CENTER",
    "WAYSTATION",
)


def is_mappable(address_street: str | None) -> bool:
    """Return True when the registry string looks like a residential address."""
    text = (address_street or "").strip().upper()
    if not text:
        return False
    return not any(marker in text for marker in NON_RESIDENTIAL_MARKERS)


def type_label(offender_type: str | None) -> str:
    value = (offender_type or "").upper()
    if "SEXUAL" in value and "VIOLENT" in value:
        return "Sexual/Violent"
    if "SEXUAL" in value:
        return "Sexual"
    if "VIOLENT" in value:
        return "Violent"
    return "Registered"


def tier_label(tier: str | None) -> str:
    value = (tier or "").strip()
    if value.upper() == "VIOLENT":
        return "Violent"
    if value.isdigit():
        return f"Tier {value}"
    return value or "Unclassified"


def _type_sql(type_filter: str) -> tuple[str, list[str]]:
    value = (type_filter or "all").strip().lower()
    if value in ("", "all"):
        return "", []
    if value == "sexual":
        return "AND UPPER(COALESCE(offender_type,'')) LIKE '%SEXUAL%'", []
    if value == "violent":
        return "AND UPPER(COALESCE(offender_type,'')) LIKE '%VIOLENT%'", []
    if value == "sexual/violent":
        return "AND UPPER(COALESCE(offender_type,'')) = 'SEXUAL/VIOLENT'", []
    return "", []


def fetch_map_features(
    conn: sqlite3.Connection,
    county: str = "",
    type_filter: str = "all",
) -> dict[str, Any]:
    """Return a FeatureCollection of mappable active registry points."""
    county = (county or "").strip().upper().replace("-", " ")
    where = [
        "status = 'active'",
        "lat IS NOT NULL",
        "lon IS NOT NULL",
    ]
    params: list[str] = []
    if county:
        where.append("UPPER(COALESCE(address_county, '')) = ?")
        params.append(county)
    type_clause, _ = _type_sql(type_filter)
    if type_clause:
        # _type_sql returns a leading "AND "; the WHERE builder joins with AND.
        where.append(type_clause[4:] if type_clause.startswith("AND ") else type_clause)

    rows = conn.execute(
        f"""
        SELECT registry_id, full_name, offender_type, tier,
               address_street, address_city, address_county, lat, lon, source_url
        FROM sex_offenders
        WHERE {' AND '.join(where)}
        ORDER BY address_county, address_city, full_name
        """,
        params,
    ).fetchall()

    features: list[dict[str, Any]] = []
    excluded = 0
    counties: dict[str, int] = {}
    for row in rows:
        if not is_mappable(row["address_street"]):
            excluded += 1
            continue
        county_name = (row["address_county"] or "").strip() or "Unknown"
        counties[county_name] = counties.get(county_name, 0) + 1
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [float(row["lon"]), float(row["lat"])],
                },
                "properties": {
                    "id": row["registry_id"],
                    "name": row["full_name"] or "—",
                    "type": type_label(row["offender_type"]),
                    "tier": tier_label(row["tier"]),
                    "city": row["address_city"] or "—",
                    "county": county_name,
                    "source_url": row["source_url"] or "",
                },
            }
        )

    return {
        "type": "FeatureCollection",
        "features": features,
        "meta": {
            "shown": len(features),
            "excluded_non_residential": excluded,
            "county_filter": county or None,
            "type_filter": (type_filter or "all") if type_filter else "all",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "counties": [
                {"county": name, "count": count}
                for name, count in sorted(counties.items())
            ],
        },
    }