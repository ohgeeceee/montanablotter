#!/usr/bin/env bash
# Gallatin County CentralSquare portal: warrants + reports archive.
# Runs from cron every 3 days; safe to run manually at any time.
set -euo pipefail
export MB_DB_PATH=/opt/montanablotter/blotter.db
cd /opt/montanablotter
exec venv/bin/python3 services/ingestion/gallatin_portal.py --all