"""Tests for the job-alert digest (one email for short-lived blips)."""

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from services.alerts import job_alert_digest


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec='seconds')


class DigestTests(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        conn = sqlite3.connect(self.db_path)
        job_alert_digest._ensure_schema(conn)
        now = datetime.now(timezone.utc)
        rows = [
            ('front_page_photo', 'failed', _iso(now - timedelta(hours=2))),
            ('front_page_photo', 'recovered', _iso(now - timedelta(hours=1))),
            ('missoula_public_report', 'failed', _iso(now - timedelta(minutes=30))),
        ]
        conn.executemany(
            'INSERT INTO job_alert_events (job_name, event, detected_at) VALUES (?, ?, ?)',
            rows,
        )
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        try:
            os.unlink(self.db_path)
        except OSError:
            pass

    def _run(self, **kwargs):
        with mock.patch.object(
            job_alert_digest, 'collect_alert_recipients', return_value=['alerts@example.com']
        ), mock.patch.object(
            job_alert_digest, 'send_plaintext_email', return_value=True
        ) as send_email:
            rc = job_alert_digest.run(db_path=self.db_path, **kwargs)
        return rc, send_email

    def test_sends_one_email_and_marks_events(self) -> None:
        rc, send_email = self._run()
        self.assertEqual(rc, 0)
        send_email.assert_called_once()
        body = send_email.call_args.args[2]
        self.assertIn('front_page_photo', body)
        self.assertIn('missoula_public_report', body)
        self.assertIn('failed at', body)
        self.assertIn('recovered at', body)

        conn = sqlite3.connect(self.db_path)
        unsent = conn.execute(
            'SELECT COUNT(*) FROM job_alert_events WHERE emailed_at IS NULL'
        ).fetchone()[0]
        conn.close()
        self.assertEqual(unsent, 0)

    def test_second_run_does_not_resend(self) -> None:
        self._run()
        rc, send_email = self._run()
        self.assertEqual(rc, 0)
        send_email.assert_not_called()

    def test_dry_run_does_not_send_or_mark(self) -> None:
        rc, send_email = self._run(dry_run=True)
        self.assertEqual(rc, 0)
        send_email.assert_not_called()
        conn = sqlite3.connect(self.db_path)
        unsent = conn.execute(
            'SELECT COUNT(*) FROM job_alert_events WHERE emailed_at IS NULL'
        ).fetchone()[0]
        conn.close()
        self.assertEqual(unsent, 3)

    def test_empty_digest_sends_nothing(self) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.execute('UPDATE job_alert_events SET emailed_at = datetime(\'now\')')
        conn.commit()
        conn.close()
        rc, send_email = self._run()
        self.assertEqual(rc, 0)
        send_email.assert_not_called()


if __name__ == '__main__':
    unittest.main()