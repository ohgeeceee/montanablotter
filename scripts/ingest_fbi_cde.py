#!/usr/bin/env python3
"""Ingest Montana MTIBRS/NIBRS crime and clearance data from the FBI CDE.

Thin CLI wrapper so the job can be run by cron/ops with a stable path:

    cd /opt/montanablotter && venv/bin/python3 scripts/ingest_fbi_cde.py --end 2025

See services/ingestion/fetchers/fbi_cde.py for the source and schema.
"""
from __future__ import annotations

import os
import sys

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from services.ingestion.fetchers.fbi_cde import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())