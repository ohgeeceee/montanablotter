#!/usr/bin/env python3
"""Cron wrapper for the job-alert digest.

Sends one email summarizing job transitions that were too short-lived to
alert on directly. See services/alerts/job_alert_digest.py.
"""

import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[2]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from services.alerts.job_alert_digest import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())