#!/usr/bin/env python3
"""Re-file consumed support@ mail into outcome folders (CLI).

Dry-run by default; pass --apply to actually move mail. Prints a per-folder
summary. Uses the same classification as the live workers, so what you see
here is exactly how new mail will be filed.

    venv/bin/python3 scripts/ops/organize_mailbox.py            # preview
    venv/bin/python3 scripts/ops/organize_mailbox.py --apply    # move
    venv/bin/python3 scripts/ops/organize_mailbox.py --census   # folder counts
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APP_ROOT))

import config  # noqa: E402  (loads .env before anything reads it)
from core import mail_routing  # noqa: E402
from email_worker import EmailWorker  # noqa: E402
import mailbox_organizer  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="move mail (default: dry run)")
    ap.add_argument("--census", action="store_true", help="only print folder counts")
    ap.add_argument("--folder", action="append", dest="folders",
                    help="source folder to re-file (repeatable; default INBOX + Processed)")
    ap.add_argument("--limit", type=int, default=None, help="only the newest N per folder")
    ap.add_argument("--quiet", action="store_true", help="summary only")
    args = ap.parse_args()

    worker = EmailWorker()
    if not worker.accounts:
        print("No IMAP account configured (MB_EMAIL_USER / MB_EMAIL_PASSWORD).")
        return 2

    if args.census:
        mail = worker._connect_imap(worker.accounts[0])
        try:
            for row in mailbox_organizer.folder_census(mail):
                count = "?" if row["count"] is None else row["count"]
                print(f"  {row['folder']:34s} {count:>6}")
        finally:
            mail.close()
            mail.logout()
        return 0

    results = mailbox_organizer.organize_mailbox(
        worker,
        dry_run=not args.apply,
        folders=args.folders,
        limit=args.limit,
        progress=None if args.quiet else print,
    )

    total_moved = 0
    for result in results:
        moved_total = sum(result["moved"].values())
        total_moved += moved_total
        print(
            f"\n{result['account']}:{result['folder']} — scanned {result['scanned']}, "
            f"{'would move' if not args.apply else 'moved'} {moved_total}, kept {result['kept']}"
        )
        for label, count in sorted(result["moved"].items(), key=lambda kv: -kv[1]):
            print(f"    {count:4d}  {label}")

    print(f"\n{'DRY RUN — re-run with --apply to move mail' if not args.apply else 'Done'} "
          f"({total_moved} message(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
