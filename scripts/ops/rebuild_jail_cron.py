#!/usr/bin/env python3
"""Rebuild the jail-roster section of ubuntu's crontab (2026-12-07).

Old stack: a */15 full sweep, six 2-hourly per-county jobs, three daily
singles, a */15 Glacier job and a */15 Hill no-op — duplicating fetches,
overlapping without a shared lock, and hammering county sites 4x/hour.
New stack: one hourly full sweep (:07, shared-locked, retry-enabled), the
existing 01:30 daily backstop sweep, and an hourly freshness check (:52).

Idempotent: if the rebuilt marker is already present it does nothing.
Backs up the previous crontab to backups/crontab-<timestamp>.txt and
refuses to touch anything if the expected section markers are not found
in exactly the expected shape.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime
from pathlib import Path

APP = Path("/opt/montanablotter")
OLD_HEADER = "# --- Jail roster ingestion (re-enabled 2026-06-14) ---"
NEW_HEADER = "# --- Jail roster ingestion (rebuilt 2026-12-07) ---"
END_PREFIX = "# --- Official police blotter"

NEW_BLOCK = """\
# --- Jail roster ingestion (rebuilt 2026-12-07) ---
# One hourly sweep of every enabled source + one daily backstop sweep at
# 01:30. Replaces the previous stack (*/15 full sweep + 2-hourly per-county
# jobs + daily singles) which duplicated fetches several times over, ran
# overlapping sweeps with no shared lock, and hammered county sites.
# MB_ROSTER_RETRY=1 gives every fetch 3 attempts with backoff inside the
# fetcher (services/ingestion/fetchers/_retry.py). The shared
# blotter_db_writer lock serializes DB writes against other writers.
# Hill County intentionally has no entry here: its DOCX roster arrives via
# email_worker (*/15, above) -- `jail_bookings.py --county hill` is a no-op.
# Freshness is enforced by check_jail_freshness.py at :52 (below): sweep
# exit codes hide per-county failures, last_success_at does not.

# Hourly sweep -- every enabled jail roster in Montana.
7 * * * * MB_ROSTER_RETRY=1 /usr/bin/nice -n 19 /opt/montanablotter/venv/bin/python3 /opt/montanablotter/job_runner.py --name jail_booking_ingest_hourly --shared-lock blotter_db_writer --wait-for-lock 1200 --timeout 900 --lock-wait-alert-after 300 --log /opt/montanablotter/logs/jail_booking_ingest.log --workdir /opt/montanablotter -- /opt/montanablotter/venv/bin/python3 /opt/montanablotter/services/ingestion/jail_bookings.py

# Daily statewide backstop sweep -- same full pass; guarantees every enabled
# source is attempted at least daily even if an hourly run is lost.
30 1 * * * MB_ROSTER_RETRY=1 /usr/bin/nice -n 19 /opt/montanablotter/venv/bin/python3 /opt/montanablotter/job_runner.py --name jail_booking_ingest_statewide_daily --shared-lock blotter_db_writer --wait-for-lock 900 --timeout 1800 --log /opt/montanablotter/logs/jail_booking_ingest.log --workdir /opt/montanablotter -- /opt/montanablotter/venv/bin/python3 /opt/montanablotter/services/ingestion/jail_bookings.py

# Jail freshness check -- flags enabled sources stale >26h that sweeps hide.
52 * * * * /usr/bin/nice -n 19 /opt/montanablotter/venv/bin/python3 /opt/montanablotter/job_runner.py --name jail_freshness_check --log /opt/montanablotter/logs/jail_freshness.log --workdir /opt/montanablotter -- /opt/montanablotter/venv/bin/python3 /opt/montanablotter/scripts/ops/check_jail_freshness.py
"""


def run(*args, **kwargs):
    return subprocess.run(*args, capture_output=True, text=True, **kwargs)


def main() -> int:
    current = run(["crontab", "-l"])
    if current.returncode != 0:
        print("crontab -l failed:", current.stderr.strip())
        return 1
    text = current.stdout

    if NEW_HEADER in text:
        print("already rebuilt (marker present); no changes")
        return 0

    lines = text.splitlines()
    try:
        start = lines.index(OLD_HEADER)
    except ValueError:
        print(f"old jail section header not found; refusing to guess. Looked for: {OLD_HEADER!r}")
        return 1
    end = None
    for i in range(start + 1, len(lines)):
        if lines[i].startswith(END_PREFIX):
            end = i
            break
    if end is None:
        print(f"end marker ({END_PREFIX!r}...) not found after jail section; refusing to guess")
        return 1

    removed = lines[start:end]
    removed_text = "\n".join(removed)
    # Sanity: we must be replacing the jail block, nothing else.
    if "jail_booking_ingest_all" not in removed_text or "jail_booking_ingest_hill" not in removed_text:
        print("section between markers does not look like the jail block; refusing")
        return 1
    removed_jobs = [ln for ln in removed if ln.strip() and not ln.lstrip().startswith("#")]

    new_lines = lines[:start] + NEW_BLOCK.rstrip("\n").splitlines() + [""] + lines[end:]
    new_text = "\n".join(new_lines) + "\n"

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = APP / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"crontab-{stamp}.txt"
    backup.write_text(text)
    print(f"backed up previous crontab to {backup}")

    tmp = Path(f"/tmp/crontab-jail-rebuild-{stamp}")
    tmp.write_text(new_text)
    install = run(["crontab", str(tmp)])
    tmp.unlink(missing_ok=True)
    if install.returncode != 0:
        print("crontab install FAILED:", install.stderr.strip())
        print(f"previous crontab preserved at {backup}; restore with: crontab {backup}")
        return 1

    verify = run(["crontab", "-l"]).stdout
    checks = {
        "hourly present": "jail_booking_ingest_hourly" in verify,
        "freshness present": "jail_freshness_check" in verify,
        "old */15 all gone": "jail_booking_ingest_all" not in verify,
        "old hill gone": "jail_booking_ingest_hill" not in verify,
        "old sanders gone": "jail_booking_ingest_sanders" not in verify,
        "old glacier gone": "jail_booking_ingest_glacier" not in verify,
        "daily kept": "jail_booking_ingest_statewide_daily" in verify,
    }
    for label, ok in checks.items():
        print(f"  {'OK ' if ok else 'BAD'} {label}")
    if not all(checks.values()):
        print("VERIFICATION FAILED — restore with:", f"crontab {backup}")
        return 1

    print(f"removed {len(removed_jobs)} old jail cron lines; installed new jail block")
    return 0


if __name__ == "__main__":
    sys.exit(main())
