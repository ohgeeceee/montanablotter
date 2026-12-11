"""Build draft Montana Public Records Act requests for counties with no roster feed.

Montana has no statewide county-jail data feed and no statute that forces a
county to publish a roster online. For the counties that remain dark after every
machine-readable source is wired, the only lawful route is a written request
under Title 2, chapter 6, part 6, MCA (the Montana Public Records Act).

This script writes one DRAFT per dark county into `civic_records_requests` with
`status='draft'` and `sent_at IS NULL`. It never sends anything: sending is a
real-world action for a human. Contact details are missing for most counties, so
each draft records the county's official sheriff page in `notes` — fill in an
email or mailing address before sending.

    venv/bin/python3 scripts/ops/build_roster_requests.py --dry-run
    venv/bin/python3 scripts/ops/build_roster_requests.py

Idempotent: a county that already has an open request of type
`jail_roster` is skipped.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

APP_ROOT = os.path.dirname(os.path.abspath(__file__))
while not os.path.isfile(os.path.join(APP_ROOT, "config.py")):
    _parent = os.path.dirname(APP_ROOT)
    if _parent == APP_ROOT:
        break
    APP_ROOT = _parent
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

DB_PATH = os.path.join(APP_ROOT, "blotter.db")

SUBJECT = "Public records request: current jail roster ({county} County, MT)"

BODY = """{date}

{agency}
{courtesy_line}

Re: Request for public records — current inmate roster

Dear Records Custodian,

Under the Montana Public Records Act, Title 2, chapter 6, part 6, Montana Code
Annotated, I request a copy of the current inmate roster for {facility}.

Specifically, for each person currently in custody, I request:

  1. Full name as recorded by the facility;
  2. Booking number and booking date;
  3. Age (or date of birth, if age is not recorded);
  4. Charges as recorded, including statute section where available;
  5. Bond amount and bond type;
  6. Holding agency, if the person is held for another jurisdiction.

I am requesting this in an electronic format (CSV, XLSX, or the same PDF the
facility already produces), sent to the reply address on this message. If the
records exist only in a report the facility already publishes, a link to that
report satisfies this request.

{statute_note}

If any portion of this request is denied, please cite the specific statutory
authority for the denial and release all segregable non-exempt portions, as
required by § 2-6-1006, MCA.

Please advise of the estimated cost before fulfilling this request if the charge
exceeds $25.

Thank you for your time.

Sincerely,

Records request — Montana Blotter
https://mtblotter.com
"""

STATUTE_NOTE = (
    "If no such record exists in electronic form, please state that in writing so "
    "the request can be closed."
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row

    dark = conn.execute(
        """
        SELECT s.county_name, s.county_slug, s.facility_name, s.roster_url,
               s.latest_error, s.notes
        FROM jail_booking_sources s
        WHERE (SELECT COUNT(*) FROM jail_bookings b WHERE b.county_slug = s.county_slug) = 0
        ORDER BY s.county_name
        """
    ).fetchall()

    created = skipped = 0
    today = datetime.now(timezone.utc).strftime("%B %d, %Y")
    for row in dark[: args.limit]:
        existing = conn.execute(
            "SELECT id FROM civic_records_requests WHERE county_slug = ? "
            "AND request_type = 'jail_roster' AND status IN ('draft','sent','awaiting')",
            (row["county_slug"],),
        ).fetchone()
        if existing:
            skipped += 1
            continue

        facility = row["facility_name"] or f"{row['county_name']} County Detention Center"
        agency = f"{row['county_name']} County Sheriff's Office"
        body = BODY.format(
            date=today,
            agency=agency,
            courtesy_line="Attn: Records Custodian / Detention Commander",
            facility=facility,
            county=row["county_name"],
            statute_note=STATUTE_NOTE,
        )
        notes = f"Official page: {row['roster_url'] or 'unknown'}. Contact missing — add email or mailing address before sending."
        if row["latest_error"]:
            notes += f" Last ingest error: {row['latest_error'][:180]}"

        if args.dry_run:
            print(f"[dry] {row['county_name']:<16} {SUBJECT.format(county=row['county_name'])}")
            created += 1
            continue

        conn.execute(
            """
            INSERT INTO civic_records_requests
                (county_slug, agency_name, request_type, subject, body, status, notes,
                 response_due_at, created_at, updated_at)
            VALUES (?, ?, 'jail_roster', ?, ?, 'draft', ?, ?, datetime('now'), datetime('now'))
            """,
            (
                row["county_slug"],
                agency,
                SUBJECT.format(county=row["county_name"]),
                body,
                notes,
                (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d"),
            ),
        )
        created += 1

    if args.dry_run:
        conn.rollback()
        print(f"\n(dry run) would create {created} drafts, {skipped} already exist")
        return 0

    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM civic_records_requests").fetchone()[0]
    print(f"created {created} drafts, skipped {skipped} existing; {total} total requests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
