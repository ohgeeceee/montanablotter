"""Focused tests for the name-removal review workflow (priority, fraud checks,
payment gate, audited approvals/rejections, and bulk atomicity).

Run against a temp DB only; this never touches production.
"""

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from services.monetization import name_removal_review as rev

SCHEMA = """
CREATE TABLE name_suppression_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_user_id INTEGER,
    email TEXT NOT NULL,
    person_name TEXT NOT NULL,
    dob TEXT,
    county TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    stripe_session_id TEXT,
    stripe_payment_id TEXT,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    applied_at TEXT,
    rejection_reason TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    ip_address TEXT,
    notes TEXT
);
CREATE TABLE suppressed_names (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_name_normalized TEXT NOT NULL,
    county TEXT,
    request_id INTEGER,
    applied_by INTEGER,
    applied_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    ip_address TEXT,
    metadata_json TEXT,
    timestamp TEXT DEFAULT (datetime('now'))
);
"""


def _hours_ago(hours: float) -> str:
    when = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    return when.strftime('%Y-%m-%d %H:%M:%S')


class ReviewTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        os.unlink(self.db_path)

    def add(self, name, email='user@example.com', county='Montana', status='pending',
            session='cs_test', payment=None, hours_ago=1.0, dob=None, public_user_id=1,
            ip='203.0.113.10'):
        cursor = self.conn.execute(
            '''
            INSERT INTO name_suppression_requests
                (public_user_id, email, person_name, dob, county, status,
                 stripe_session_id, stripe_payment_id, created_at, ip_address)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (public_user_id, email, name, dob, county, status, session, payment,
             _hours_ago(hours_ago), ip),
        )
        self.conn.commit()
        return cursor.lastrowid

    def analyze(self):
        rows = [dict(row) for row in self.conn.execute(
            'SELECT * FROM name_suppression_requests ORDER BY id'
        ).fetchall()]
        return rev.analyze_requests(rows, conn=self.conn)

    def audit_rows(self):
        return [dict(row) for row in self.conn.execute(
            'SELECT * FROM audit_logs ORDER BY id'
        ).fetchall()]

    def test_sla_and_age_sorting(self):
        old = self.add('Old Person', hours_ago=100)
        new = self.add('New Person', hours_ago=1)
        analysis = self.analyze()
        by_id = {item['id']: item for item in analysis}
        self.assertEqual(by_id[old]['sla_state'], 'overdue')
        self.assertEqual(by_id[new]['sla_state'], 'ok')
        self.assertEqual(analysis[0]['id'], old)  # oldest wins on priority
        self.assertEqual(rev.sla_counts(analysis)['overdue'], 1)

    def test_duplicate_cluster_tier_and_flags(self):
        ids = [
            self.add('Duplicate Person', session='cs_dup_1', hours_ago=50),
            self.add('Duplicate Person', session='cs_dup_2', hours_ago=49),
            self.add('Duplicate Person', session='cs_dup_3', hours_ago=48),
        ]
        analysis = self.analyze()
        by_id = {item['id']: item for item in analysis}
        for request_id in ids:
            item = by_id[request_id]
            self.assertEqual(item['tier'], 2)
            self.assertEqual(item['cluster_size'], 3)
            codes = {flag['code'] for flag in item['flags']}
            self.assertIn('DUP_NAME_COUNTY', codes)
            self.assertEqual(item['duplicate_ids'], sorted(set(ids) - {request_id}))

    def test_duplicate_payment_is_fraud_tier(self):
        first = self.add('Payment Person', payment='pi_shared', hours_ago=10)
        second = self.add('Payment Person', payment='pi_shared', hours_ago=9)
        analysis = self.analyze()
        by_id = {item['id']: item for item in analysis}
        for request_id in (first, second):
            self.assertEqual(by_id[request_id]['tier'], 1)
            self.assertIn('DUP_PAYMENT', {flag['code'] for flag in by_id[request_id]['flags']})

    def test_ambiguous_dob_flagged_but_iso_not(self):
        ambiguous = self.add('Ambiguous DOB', dob='01/20.2025', hours_ago=2)
        clean = self.add('Clean DOB', dob='2025-01-20', hours_ago=2)
        by_id = {item['id']: item for item in self.analyze()}
        self.assertIn('AMBIGUOUS_DOB', {f['code'] for f in by_id[ambiguous]['flags']})
        self.assertNotIn('AMBIGUOUS_DOB', {f['code'] for f in by_id[clean]['flags']})

    def test_approve_without_payment_requires_attestation(self):
        request_id = self.add('No Payment ID', session='cs_test_1', hours_ago=3)
        result = rev.review_request(self.conn, request_id, 'approve', actor_id=7)
        self.assertFalse(result['ok'])
        self.assertEqual(self.conn.execute(
            'SELECT status FROM name_suppression_requests WHERE id = ?', (request_id,)
        ).fetchone()['status'], 'pending')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM suppressed_names').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM audit_logs').fetchone()[0], 0)

        result = rev.review_request(
            self.conn, request_id, 'approve', actor_id=7, payment_verified=True
        )
        self.assertTrue(result['ok'], result)
        row = self.conn.execute(
            'SELECT status, reviewed_by, applied_at FROM name_suppression_requests WHERE id = ?',
            (request_id,),
        ).fetchone()
        self.assertEqual(row['status'], 'applied')
        self.assertEqual(row['reviewed_by'], 7)
        self.assertIsNotNone(row['applied_at'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM suppressed_names').fetchone()[0], 1)
        audits = self.audit_rows()
        self.assertEqual(len(audits), 2)  # per-request + bulk summary
        self.assertEqual(audits[0]['action'], 'name_removal.approve')
        metadata = json.loads(audits[0]['metadata_json'])
        self.assertTrue(metadata['payment_verified'])
        self.assertFalse(metadata['had_payment_id'])
        self.assertTrue(metadata['suppression_inserted'])

    def test_approve_requires_checkout_or_payment(self):
        request_id = self.add('Unpaid No Session', session=None, payment=None, hours_ago=80)
        result = rev.review_request(
            self.conn, request_id, 'approve', actor_id=7, payment_verified=True
        )
        self.assertFalse(result['ok'])
        self.assertIn('No checkout session', result['error'])
        self.assertEqual(self.conn.execute(
            'SELECT status FROM name_suppression_requests WHERE id = ?', (request_id,)
        ).fetchone()['status'], 'pending')

    def test_approve_with_payment_id_applies(self):
        request_id = self.add('Paid Person', payment='pi_test_1', hours_ago=2)
        result = rev.review_request(self.conn, request_id, 'approve', actor_id=3)
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['suppression_inserted'])
        self.assertEqual(self.conn.execute(
            'SELECT status FROM name_suppression_requests WHERE id = ?', (request_id,)
        ).fetchone()['status'], 'applied')

    def test_reject_requires_reason(self):
        request_id = self.add('Reject Me', hours_ago=4)
        result = rev.review_request(self.conn, request_id, 'reject', actor_id=7, reason='  ')
        self.assertFalse(result['ok'])
        self.assertIn('reason', result['error'].lower())
        result = rev.review_request(
            self.conn, request_id, 'reject', actor_id=7, reason='Duplicate spam submission'
        )
        self.assertTrue(result['ok'], result)
        row = self.conn.execute(
            'SELECT status, rejection_reason, reviewed_by FROM name_suppression_requests WHERE id = ?',
            (request_id,),
        ).fetchone()
        self.assertEqual(row['status'], 'rejected')
        self.assertEqual(row['rejection_reason'], 'Duplicate spam submission')
        self.assertEqual(row['reviewed_by'], 7)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM suppressed_names').fetchone()[0], 0)
        actions = {row['action'] for row in self.audit_rows()}
        self.assertIn('name_removal.reject', actions)

    def test_bulk_approve_is_atomic_when_payment_gate_fails(self):
        paid = self.add('Bulk Paid', payment='pi_bulk_1', hours_ago=5)
        unpaid = self.add('Bulk Unpaid', session='cs_bulk_2', hours_ago=6)
        result = rev.bulk_review(
            self.conn, [paid, unpaid], 'approve', actor_id=7, payment_verified=False
        )
        self.assertFalse(result['ok'])
        statuses = {
            row['id']: row['status']
            for row in self.conn.execute('SELECT id, status FROM name_suppression_requests').fetchall()
        }
        self.assertEqual(statuses[paid], 'pending')
        self.assertEqual(statuses[unpaid], 'pending')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM suppressed_names').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM audit_logs').fetchone()[0], 0)

    def test_bulk_reject_audits_each_and_summary(self):
        first = self.add('Bulk Reject One', hours_ago=3)
        second = self.add('Bulk Reject Two', hours_ago=4)
        result = rev.bulk_review(
            self.conn, [first, second], 'reject', actor_id=9, reason='Duplicate submissions'
        )
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(result['processed']), 2)
        statuses = {
            row['id']: row['status']
            for row in self.conn.execute('SELECT id, status FROM name_suppression_requests').fetchall()
        }
        self.assertEqual(statuses[first], 'rejected')
        self.assertEqual(statuses[second], 'rejected')
        audits = self.audit_rows()
        self.assertEqual(len(audits), 3)  # two per-request + one summary
        self.assertEqual({row['action'] for row in audits[:2]}, {'name_removal.reject'})
        summary = audits[-1]
        self.assertEqual(summary['action'], 'name_removal.bulk_reject')
        metadata = json.loads(summary['metadata_json'])
        self.assertEqual(metadata['batch_id'], result['batch_id'])
        self.assertEqual(metadata['count'], 2)

    def test_bulk_skips_terminal_requests(self):
        done = self.add('Already Done', status='applied', payment='pi_done', hours_ago=2)
        open_id = self.add('Bulk Open', payment='pi_open', hours_ago=3)
        result = rev.bulk_review(
            self.conn, [done, open_id], 'approve', actor_id=4
        )
        self.assertTrue(result['ok'], result)
        self.assertEqual([item['id'] for item in result['processed']], [open_id])
        self.assertEqual([item['id'] for item in result['skipped']], [done])
        self.assertEqual(self.conn.execute(
            'SELECT COUNT(*) FROM suppressed_names WHERE request_id = ?', (done,)
        ).fetchone()[0], 0)

    def test_double_approve_is_idempotent(self):
        request_id = self.add('Idempotent', payment='pi_idem', hours_ago=2)
        first = rev.review_request(self.conn, request_id, 'approve', actor_id=1)
        second = rev.review_request(self.conn, request_id, 'approve', actor_id=2)
        self.assertTrue(first['ok'])
        self.assertTrue(second['ok'])
        self.assertEqual(second.get('skipped'), True)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM suppressed_names').fetchone()[0], 1)

    def test_filters_and_sorting(self):
        self.add('Filter Old', hours_ago=100)
        self.add('Filter New', hours_ago=2)
        applied = self.add('Filter Applied', status='applied', payment='pi_filter', hours_ago=1)
        analysis = self.analyze()
        unreviewed = rev.select_rows(analysis, status='unreviewed')
        self.assertNotIn(applied, [item['id'] for item in unreviewed])
        oldest = rev.select_rows(analysis, status='all', sort='age')
        self.assertEqual(oldest[0]['person_name'], 'Filter Old')
        overdue = rev.select_rows(analysis, status='overdue')
        self.assertEqual([item['person_name'] for item in overdue], ['Filter Old'])
        searched = rev.select_rows(analysis, status='all', q='filter new')
        self.assertEqual([item['person_name'] for item in searched], ['Filter New'])

    def test_select_rows_flagged_and_overdue_filters(self):
        self.add('Flagged Old', hours_ago=100)
        self.add('Clean New', payment='pi_clean', session='cs_clean', public_user_id=2,
                 email='clean@example.com', hours_ago=1)
        analysis = self.analyze()
        flagged = rev.select_rows(analysis, status='flagged')
        self.assertEqual([item['person_name'] for item in flagged], ['Flagged Old'])
        overdue = rev.select_rows(analysis, status='all', overdue=True)
        self.assertEqual([item['person_name'] for item in overdue], ['Flagged Old'])


if __name__ == '__main__':
    unittest.main()