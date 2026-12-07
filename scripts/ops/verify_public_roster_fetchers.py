#!/usr/bin/env python3
"""Verify public_roster_inmate fetchers after the UA change (Glacier WAF
blocked the old UA string). Read-only: fetches, prints counts only."""
import sys
sys.path.insert(0, "/opt/montanablotter")
from services.ingestion.fetchers.public_roster_inmate import (
    fetch_fallon_bookings, fetch_fergus_bookings, fetch_glacier_bookings,
    fetch_roosevelt_bookings, fetch_big_horn_bookings,
)

CASES = [
    ("fallon", fetch_fallon_bookings, "https://falloncountymt.gov/sheriff"),
    ("fergus", fetch_fergus_bookings, "https://fergusmt.gov/detention-center-roster"),
    ("glacier", fetch_glacier_bookings, "https://glaciercountymt.gov/category/jail-roster/"),
    ("roosevelt", fetch_roosevelt_bookings, "https://www.rooseveltcountymt.gov/sheriff-coroner/"),
    ("big-horn", fetch_big_horn_bookings, "https://www.bighorncountymt.gov/239/Detention"),
]

for name, fn, url in CASES:
    try:
        recs = fn(url)
        sample = [r.person_name for r in recs[:2]]
        print(f"{name:10} OK fetched={len(recs)} sample={sample}")
    except Exception as e:
        print(f"{name:10} ERR {type(e).__name__}: {str(e)[:160]}")
