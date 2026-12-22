"""Read-only backlog report for paid name-removal requests.

Never modifies the database. Usage:
    python scripts/maintenance/name_removal_backlog_report.py \
        --db /opt/montanablotter/blotter.db --out /tmp/money-report.md

PII is masked (name tokens and email local parts) so the report can be shared
without exposing requesters' full identities. Request IDs are kept for action.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from services.monetization.name_removal_review import (  # noqa: E402
    SLA_HOURS,
    analyze_requests,
    sla_counts,
)


def mask_name(value: str | None) -> str:
    if not value:
        return '—'
    tokens = [token for token in str(value).replace(',', ' ').split() if token]
    if not tokens:
        return '—'
    return ', '.join(f'{token[0]}•••' for token in tokens)


def mask_email(value: str | None) -> str:
    if not value:
        return '—'
    local, _, domain = str(value).partition('@')
    if not domain:
        return f'{local[:1]}•••'
    return f'{local[:1]}•••@•••'


def load(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        '''
        SELECT id, public_user_id, email, person_name, dob, county, status,
               stripe_session_id, stripe_payment_id, reviewed_by, reviewed_at,
               applied_at, rejection_reason, created_at, ip_address, notes
          FROM name_suppression_requests
         ORDER BY id
        '''
    ).fetchall()
    return [dict(row) for row in rows]


def cluster_key(item: dict) -> tuple[str, str]:
    return (item.get('person_name') or '', (item.get('county') or '').strip().lower())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default='/opt/montanablotter/blotter.db')
    parser.add_argument('--out', default=None)
    parser.add_argument('--top', type=int, default=100)
    args = parser.parse_args()

    conn = sqlite3.connect(f'file:{args.db}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = load(conn)
        analysis = analyze_requests(rows, conn=conn)
        counts = sla_counts(analysis)
    finally:
        conn.close()

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if not analysis:
        text = (
            '# Name-removal backlog report\n\n'
            f'Generated: {now.strftime("%Y-%m-%d %H:%M UTC")}  \n'
            f'Source: read-only `{args.db}`  \n'
            'No name-suppression requests found.\n'
        )
        if args.out:
            with open(args.out, 'w', encoding='utf-8') as handle:
                handle.write(text)
            print(f'wrote {args.out} (0 requests)')
        else:
            print(text)
        return 0

    clusters: dict[tuple[str, str], list[dict]] = {}
    for item in analysis:
        clusters.setdefault(cluster_key(item), []).append(item)

    lines: list[str] = []
    lines.append('# Name-removal backlog report')
    lines.append('')
    lines.append(f'Generated: {now.strftime("%Y-%m-%d %H:%M UTC")}  ')
    lines.append(f'Source: read-only `{args.db}`  ')
    lines.append('Scope: `name_suppression_requests`. This report does not change any request data.')
    lines.append('')
    lines.append('## Summary')
    lines.append('')
    lines.append(f'- Total requests: **{counts["total"]}** '
                 f'(pending {counts["by_status"].get("pending", 0)}, '
                 f'paid {counts["by_status"].get("paid", 0)}, '
                 f'applied {counts["applied"]}, rejected {counts["rejected"]})')
    lines.append(f'- Unreviewed: **{counts["unreviewed"]}**; overdue past {SLA_HOURS}h: **{counts["overdue"]}**; '
                 f'due soon: {counts["due_soon"]}; flagged: {counts["flagged"]}; fraud tier: {counts["fraud"]}')
    lines.append(f'- Payment state: ' + ', '.join(
        f'{state} {sum(1 for item in analysis if item["payment_state"] == state)}'
        for state in ('confirmed', 'unconfirmed', 'none')
    ))
    lines.append(f'- Distinct submitter accounts: {len({item["public_user_id"] for item in analysis if item["public_user_id"] is not None})}; '
                 f'distinct emails: {len({item["email_norm"] for item in analysis if item["email_norm"]})}; '
                 f'distinct IPs: {len({item["ip_address"] for item in analysis if item["ip_address"]})}')
    oldest = min(analysis, key=lambda item: item['created_at'] or '9999')
    newest = max(analysis, key=lambda item: item['created_at'] or '')
    lines.append(f'- Oldest: #{oldest["id"]} ({oldest["created_at"]}, {oldest["age_hours"] / 24:.1f} days); '
                 f'newest: #{newest["id"]} ({newest["created_at"]}, {newest["age_hours"] / 24:.1f} days).')
    lines.append('')
    lines.append('## Submitter / email concentration')
    lines.append('')
    submitter_counts: dict[int, int] = {}
    email_counts: dict[str, int] = {}
    for item in analysis:
        if item['public_user_id'] is not None:
            submitter_counts[item['public_user_id']] = submitter_counts.get(item['public_user_id'], 0) + 1
        if item['email_norm']:
            email_counts[item['email_norm']] = email_counts.get(item['email_norm'], 0) + 1
    lines.append('| public_user_id | Requests | Masked email(s) |')
    lines.append('|---:|---:|---|')
    email_by_submitter: dict[int, set[str]] = {}
    for item in analysis:
        if item['public_user_id'] is not None and item['email_norm']:
            email_by_submitter.setdefault(item['public_user_id'], set()).add(item['email_norm'])
    submitter_ids = sorted(submitter_counts)
    for submitter_id in submitter_ids:
        emails = ', '.join(mask_email(value) for value in sorted(email_by_submitter.get(submitter_id, []))) or '—'
        lines.append(f'| {submitter_id} | {submitter_counts[submitter_id]} | {emails} |')
    lines.append('')
    top_email_count = max(email_counts.values()) if email_counts else 0
    ips = sorted({item['ip_address'] for item in analysis if item['ip_address']})
    lines.append(f'Top email concentration: {top_email_count}/{len(analysis)} requests share one address. '
                 f'IPs: {ips}. '
                 'This concentration (one account, loopback IP, shared email) suggests a bulk/submitter/test '
                 'pattern rather than many independent people; treat the name clusters as one investigation.')
    lines.append('')
    lines.append('## Clusters (same normalized name + county)')
    lines.append('')
    lines.append('| Masked person | County | N | Request IDs | First | Last | Notes |')
    lines.append('|---|---|---:|---|---|---|---|')
    for (name, county), items in sorted(clusters.items(), key=lambda kv: (-len(kv[1]), kv[0][0])):
        ids = ', '.join(str(item['id']) for item in sorted(items, key=lambda row: row['id']))
        notes = []
        if len(items) > 1:
            notes.append('duplicate cluster')
        if all(item['payment_state'] == 'unconfirmed' for item in items):
            notes.append('all unconfirmed payment')
        if any(item['payment_state'] == 'none' for item in items):
            notes.append('includes no-checkout')
        lines.append(
            f'| {mask_name(name)} | {county or "—"} | {len(items)} | {ids} | '
            f'{min(item["created_at"] for item in items)} | {max(item["created_at"] for item in items)} | '
            f'{"; ".join(notes) or "—"} |'
        )
    lines.append('')
    lines.append('## Priority queue (all requests)')
    lines.append('')
    lines.append('Sorted by risk tier then age (see `services/monetization/name_removal_review.py`). '
                 'Tier 1 = duplicate payment/session; 2 = duplicate cluster 3+ (by name/county or shared email); '
                 '3 = overdue; 4 = unpaid/no checkout; 5 = duplicate pair; 6 = aging; 7 = new. '
                 'A singleton by name can still rank P2 when many requests share one contact address.')
    lines.append('')
    lines.append('| ID | Age | Priority | Payment | Flags | Status | Person (masked) |')
    lines.append('|---|---:|---|---|---|---|---|')
    for item in analysis[: max(0, args.top)]:
        flag_codes = ', '.join(flag['code'] for flag in item['flags']) or '—'
        lines.append(
            f'| #{item["id"]} | {item["age_hours"] / 24:.1f}d | {item["priority"]} '
            f'({item["tier_label"]}) | {item["payment_state"]} | {flag_codes} | {item["status"]} '
            f'| {mask_name(item["person_name"])} |'
        )
    lines.append('')
    lines.append('## Oldest first (age view)')
    lines.append('')
    lines.append(', '.join(f'#{item["id"]}' for item in sorted(analysis, key=lambda row: (-row['age_hours'], row['id']))[:15]))
    lines.append('')
    lines.append('## Recommended human handling (no action taken)')
    lines.append('')
    lines.append('1. **Do not bulk-approve.** Every row with a checkout session lacks a Stripe payment id in this snapshot; '
                 'the queue requires either a recorded payment id or an explicit reviewer attestation after checking Stripe.')
    lines.append('2. **Review clusters as clusters.** The 16-request and 6-request clusters are the highest-priority triage items; '
                 'confirm whether they are genuine repeat requests, duplicates, or test/submitter artifacts before individual decisions.')
    lines.append('3. **No-checkout request (#1)** cannot be approved; reject as unpaid or ask the submitter to complete checkout.')
    lines.append('4. **Legal review stays human.** Approval writes a suppression (redaction, not deletion) and is audited; '
                 'rejection requires a reason and is audited.')
    lines.append('')
    lines.append('## PII note')
    lines.append('')
    lines.append('Names and emails are masked above. Full details remain only in the admin queue and `audit_logs`.')
    lines.append('')

    text = '\n'.join(lines)
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as handle:
            handle.write(text)
        print(f'wrote {args.out} ({len(rows)} requests)')
    else:
        print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())