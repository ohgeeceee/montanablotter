#!/usr/bin/env python3
"""Daily lifecycle email runner for Montana Blotter subscribers.

Run manually or from cron.  The dedupe ledger lives in lifecycle_emails, so
a retry or a manual run cannot send the same stage twice.  Use --dry-run to
see who would receive what without touching SMTP.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path('/opt/montanablotter')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from init_db import ensure_lifecycle_email_schema  # noqa: E402
from services.monetization.lifecycle import run_lifecycle  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description='Send Montana Blotter lifecycle emails')
    parser.add_argument('--limit', type=int, default=100, help='max users to consider per run')
    parser.add_argument('--dry-run', action='store_true', help='print due emails without sending')
    parser.add_argument('--db', default=os.environ.get('MB_DB_PATH', str(ROOT / 'blotter.db')))
    args = parser.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    try:
        ensure_lifecycle_email_schema(conn)
        result = run_lifecycle(
            conn,
            now=None,
            limit=max(1, args.limit),
            dry_run=args.dry_run,
        )
        print(json.dumps(result, default=str, sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
