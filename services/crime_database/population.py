"""Montana county population estimates used for crude crime/crash rates.

The 2020 base and 2024 estimate come from the Census Bureau's county
population estimates file (CO-EST2024). The CSV is intentionally checked in so
a clean database migration can seed the table without a network call.
"""

from __future__ import annotations

import csv
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

CSV_PATH = Path(__file__).resolve().parents[2] / "data" / "county_population_mt.csv"
SOURCE = "U.S. Census Bureau Vintage 2024 county population estimates (CO-EST2024)"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_county_population_schema(conn: sqlite3.Connection) -> None:
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS county_population (
            county TEXT PRIMARY KEY,
            population_2020 INTEGER NOT NULL,
            population_2024 INTEGER NOT NULL,
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    if not CSV_PATH.exists():
        conn.commit()
        return

    rows: list[tuple[str, int, int, str, str]] = []
    with CSV_PATH.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            county = (row.get("county") or "").strip().upper()
            if not county:
                continue
            rows.append(
                (
                    county,
                    int(row["population_2020"]),
                    int(row["population_2024"]),
                    row.get("source") or SOURCE,
                    _now_iso(),
                )
            )

    cursor.executemany(
        """
        INSERT INTO county_population
            (county, population_2020, population_2024, source, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(county) DO UPDATE SET
            population_2020 = excluded.population_2020,
            population_2024 = excluded.population_2024,
            source = excluded.source,
            updated_at = excluded.updated_at
        """,
        rows,
    )
    conn.commit()