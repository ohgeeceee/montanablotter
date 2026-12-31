#!/usr/bin/env python3
"""Notify one support ticket to Discord, but only once.

The production poll_support_imap.py already tracks discord_notified_at and
uses fcntl locking.  This wrapper is for manual/agent re-notification and for
tests: it skips tickets that have already been notified unless --force is used.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, "/opt/montanablotter")
import support_triage as st  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticket-id", type=int, required=True)
    parser.add_argument("--force", action="store_true", help="re-notify even if discord_notified_at is set")
    args = parser.parse_args()

    ticket = st.get_ticket(args.ticket_id)
    if not ticket:
        print(f"No support ticket #{args.ticket_id}.")
        return 2
    if ticket.get("status") not in {"pending_review", "auto_replied", "closed_ignored"}:
        print(f"Ticket #{args.ticket_id} is already {ticket.get('status')}; nothing to notify.")
        return 0
    if ticket.get("discord_notified_at") and not args.force:
        print(f"Ticket #{args.ticket_id} already notified at {ticket.get('discord_notified_at')}.")
        return 0
    ok = st.post_discord(ticket)
    if not ok:
        print("Could not post to Discord; check MB_SUPPORT_DISCORD_WEBHOOK and network.", file=sys.stderr)
        return 1
    st.update_ticket(args.ticket_id, discord_notified_at=st.utcnow())
    print(f"Posted ticket #{args.ticket_id} to Discord.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())