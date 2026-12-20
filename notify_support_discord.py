#!/usr/bin/env python3
"""Post a support ticket's escalation card to the configured Discord webhook.

Usage:
    python notify_support_discord.py --ticket-id 12

Exits 0 when the card was posted (or the ticket had no pending action),
non-zero when the ticket is missing or the webhook failed.
"""

from __future__ import annotations

import argparse
import logging
import sys

import support_triage as st


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticket-id", type=int, required=True)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    ticket = st.get_ticket(args.ticket_id)
    if not ticket:
        print(f"No support ticket #{args.ticket_id}.")
        return 2

    if ticket.get("status") not in {"pending_review", "auto_replied", "closed_ignored"}:
        print(f"Ticket #{args.ticket_id} is already {ticket.get('status')}; nothing to notify.")
        return 0

    ok = st.post_discord(ticket)
    if ok:
        st.update_ticket(args.ticket_id, discord_notified_at=st.utcnow())
        print(f"Posted ticket #{args.ticket_id} to Discord.")
        return 0

    print(f"Could not post ticket #{args.ticket_id}; check MB_SUPPORT_DISCORD_WEBHOOK.")
    return 1


if __name__ == "__main__":
    sys.exit(main())