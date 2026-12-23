# Support Triage — Email Pipeline (v1)

This adds an automated triage and reply path for `support@mtblotter.com`.

**Scope:** email only. Facebook/Instagram DMs and web contact forms are not wired
into this pipeline yet.

## What it does

Every 5 minutes, `poll_support_imap.py` checks the support inbox for unread
mail and:

1. Leaves county blotter/roster mail alone for the existing ingestion worker.
   This includes attachment-only messages (empty body) such as HCSO's daily
   DOCX roster and Havre PD media logs; they are detected by sender domain +
   PDF/DOCX attachment + blotter wording, left in INBOX (the ingestion worker
   scans SINCE, not UNSEEN), and marked read so the poller does not rescan
   them every five minutes.
2. Leaves bounces and site-generated notifications alone.
3. Classifies each remaining message into exactly one category:
   `removal_request`, `factual_correction`, `legal_threat`, `b2b_inquiry`,
   `bug_report`, `general_faq`, or `spam_or_abuse`.
4. Reads the message, extracts a name/county/booking number when possible, and
   does a **read-only** lookup in `jail_bookings` for a draft/review context.
5. Logs a row in `support_tickets` with the classification, draft reply, and any
   record match.
6. Auto-replies only to clean `general_faq` or `b2b_inquiry` messages with no
   attachments and no escalation language. Everything else is queued for Jon.
7. Moves normal support mail to an `INBOX.Support.*` folder. County
   blotter/roster mail is left in INBOX (see step 1) so the ingestion worker
   can process it.

## Files

- `support_triage.py` — classification, entity extraction, read-only lookup,
  reply templates, ticket logging, Discord webhook payload, SMTP sending.
- `poll_support_imap.py` — IMAP poller, folder claims, attachment storage,
  stale-processing recovery, cron entry point.
- `notify_support_discord.py` — re-posts a ticket's escalation card
  (`--ticket-id N`).
- `tests/test_support_triage_manual.py` — classification/lookup smoke checks.
- `tests/test_webhook_payload.py` — local webhook payload check.
- `tests/send_test_mail.py faq|bug` — sends a labeled test message.
- `tests/send_attachment_test.py` — sends a removal request with a dummy PDF.
- `tests/cleanup_test_data.py` — removes test tickets/messages (use only for
  obviously labeled test data).

## Database

The live database is SQLite at `/opt/montanablotter/blotter.db` (config
`MB_DB_PATH`), not PostgreSQL. The ticket table is therefore SQLite-compatible:

```sql
CREATE TABLE IF NOT EXISTS support_tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    channel TEXT NOT NULL,
    sender_handle TEXT NOT NULL,
    category TEXT NOT NULL,
    urgency TEXT NOT NULL,
    summary TEXT NOT NULL,
    raw_message TEXT NOT NULL,
    has_attachments INTEGER NOT NULL DEFAULT 0,
    matched_record_id TEXT,
    db_match_summary TEXT,
    draft_reply TEXT,
    status TEXT NOT NULL DEFAULT 'pending_review',
    reviewed_by TEXT,
    resolved_at TEXT,
    external_id TEXT UNIQUE,
    reviewed_at TEXT,
    discord_notified_at TEXT,
    attachment_paths TEXT
);
```

The poller creates/upgrades this table on every run. If the site later moves to
PostgreSQL, the original PostgreSQL DDL in the spec can be used instead; the
code only uses portable inserts/selects.

## Folders

- `INBOX.Support.Processing` — transient claim while a message is handled.
- `INBOX.Support.Pending` — queued for Jon (removals, corrections, legal,
  bugs, attachments, anything uncertain).
- `INBOX.Support.Replied` — auto-replied.
- `INBOX.Support.Ignored` — benign spam/bounces/no-action mail.

Messages are copied to the final folder and removed from INBOX. If a run dies
while a message is in Processing, the poller returns it to INBOX after 15
minutes.

## Auto-replies

Auto-reply is enabled by default for:

- `general_faq` with a clear FAQ/data-source/person-status question, no
  attachments, and no escalation language.
- `b2b_inquiry` with a clear business/media/feed/sponsorship signal, no
  attachments, and no escalation language.

It is disabled for removal requests, corrections, legal threats, bug reports,
any message with an attachment, spam/abuse, and anything ambiguous. The
templates never confirm or deny custody, never promise removal, and never give
legal advice.

To disable auto-replies without editing code:

```bash
MB_SUPPORT_AUTO_REPLY=0 /opt/montanablotter/venv/bin/python /opt/montanablotter/poll_support_imap.py
```

To disable globally for the cron job, add this to `/opt/montanablotter/.env`:

```env
MB_SUPPORT_AUTO_REPLY=0
```

## Cron

Added to the ubuntu crontab, offset from the existing email worker:

```cron
7-59/5 * * * * /opt/montanablotter/venv/bin/python /opt/montanablotter/poll_support_imap.py >> /opt/montanablotter/logs/support_triage.log 2>&1
```

The poller also uses an `flock` so overlapping runs cannot double-claim mail.

To pause it temporarily:

```bash
crontab -l | grep -v 'poll_support_imap.py' | crontab -
```

To restore, re-add the line above (backup is at
`/opt/montanablotter/logs/crontab.backup`).

## Discord escalation cards

Pending tickets are intended to post an embed to Jon's private Discord channel
with the category, urgency, sender, reason, DB match, and proposed reply.

Set the webhook URL in `/opt/montanablotter/.env`:

```env
MB_SUPPORT_DISCORD_WEBHOOK=https://discord.com/api/webhooks/...
```

The poller reads it on every run; no service restart is required. To test
without sending a real message, run:

```bash
cd /opt/montanablotter
venv/bin/python notify_support_discord.py --ticket-id 1
```

Until a webhook is configured, pending tickets are still logged and the email
is still in `INBOX.Support.Pending`, but Jon will not get a Discord ping. The
log line `No MB_SUPPORT_DISCORD_WEBHOOK configured` is the signal. This
deployment currently does not have the webhook set, so the first live pending
items will queue in the database/log until it is added.

## Manual test

1. Send a test message to `support@mtblotter.com` (for example from an
   external account) with a clear subject/body.
2. Watch the log:
   ```bash
   tail -f /opt/montanablotter/logs/support_triage.log
   ```
3. Or dry-run without touching the mailbox:
   ```bash
   cd /opt/montanablotter
   venv/bin/python poll_support_imap.py --dry-run --limit 1
   ```
4. Check the ticket:
   ```bash
   venv/bin/python -c "
   import sqlite3
   con = sqlite3.connect('/opt/montanablotter/blotter.db')
   for r in con.execute('SELECT id, category, urgency, status, summary FROM support_tickets ORDER BY id DESC LIMIT 5'):
       print(r)
   "
   ```

The included `tests/send_test_mail.py` sends self-tests from
`support-test@mtblotter.com`; `tests/cleanup_test_data.py` removes tickets and
messages whose subject/sender is clearly a test.

## Safety rules enforced

- Read-only record lookup; no edits/deletes to `records`, `jail_bookings`, or
  `blotters`.
- No removal promises; removal requests ask for court documentation and route
  to Jon.
- No legal conclusions, guilt/innocence language, or court-outcome guesses.
- Arrests/bookings are treated as public records, not convictions.
- No internal scraping schedules, IPs, API keys, or other users' contact details.
- Any attachment goes to human review; attachments are saved under
  `/opt/montanablotter/support_attachments` with `0700`/`0600` permissions for
  review, not ingested into the blotter database.

## Not done yet

- Facebook/Instagram DM and web-form ingestion.
- True one-click “Approve & Send / Edit / Ignore” Discord buttons. A webhook
  can post a card but cannot receive button clicks; the current card is a review
  handoff, and the email remains in the Pending folder for Jon to action.
- An admin support-queue page. Tickets are queryable in SQLite and via
  `notify_support_discord.py`.
- A PostgreSQL migration (the live DB is SQLite).