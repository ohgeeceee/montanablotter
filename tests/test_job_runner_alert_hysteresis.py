"""Tests for job_runner alerting: hysteresis, digest events, known failures.

The alert policy deliberately distinguishes a persistent outage (one email,
then reminders) from a one-off blip (no email; included in the digest). These
tests pin that behaviour down so a future change can't quietly reintroduce
per-run emails.
"""

import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import job_runner


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec='seconds')


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    job_runner._ensure_schema(conn)
    return conn


def _set_state(conn: sqlite3.Connection, job_name: str, **fields) -> None:
    values = {
        'last_status': 'ok',
        'last_exit_code': 0,
        'last_started_at': None,
        'last_finished_at': None,
        'last_duration_seconds': None,
        'last_output_excerpt': '',
        'updated_at': None,
        'last_alert_sent_at': None,
        'failure_streak': 0,
        'failure_started_at': None,
        'failure_alerted_at': None,
    }
    values.update(fields)
    conn.execute(
        '''
        INSERT OR REPLACE INTO scheduled_job_state (
            job_name, last_status, last_exit_code, last_started_at,
            last_finished_at, last_duration_seconds, last_output_excerpt,
            updated_at, last_alert_sent_at, failure_streak,
            failure_started_at, failure_alerted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            job_name,
            values['last_status'],
            values['last_exit_code'],
            values['last_started_at'],
            values['last_finished_at'],
            values['last_duration_seconds'],
            values['last_output_excerpt'],
            values['updated_at'],
            values['last_alert_sent_at'],
            values['failure_streak'],
            values['failure_started_at'],
            values['failure_alerted_at'],
        ),
    )


def _alert(
    conn: sqlite3.Connection | None,
    previous_state: dict | None,
    *,
    job_name: str = 'email_worker',
    status: str = 'failed',
    output: str = 'boom',
    send_result: bool = True,
):
    with mock.patch('job_runner.collect_alert_recipients', return_value=['alerts@example.com']), \
         mock.patch('job_runner._fallback_recipients', return_value=['alerts@example.com']), \
         mock.patch('job_runner.send_plaintext_email', return_value=send_result) as send_email:
        job_runner._maybe_send_alert(
            conn=conn,
            previous_state=previous_state,
            job_name=job_name,
            command_text='python3 job.py',
            status=status,
            exit_code=1,
            started_at=_iso(_now()),
            finished_at=_iso(_now()),
            duration_seconds=1.0,
            output_excerpt=output,
        )
    return send_email


def _state_row(conn: sqlite3.Connection, job_name: str) -> sqlite3.Row:
    return conn.execute(
        'SELECT * FROM scheduled_job_state WHERE job_name = ?', (job_name,)
    ).fetchone()


class IsKnownFailureTests(unittest.TestCase):
    def test_returns_false_for_unknown_job(self) -> None:
        output = 'ERROR Page.goto: net::ERR_CONNECTION_RESET at https://example.com'
        self.assertFalse(job_runner._is_known_failure('nonexistent_job', output))

    def test_returns_false_for_empty_output(self) -> None:
        output = 'montana-supreme-court-oral-arguments: cases=1 events=1 filings=0'
        self.assertFalse(job_runner._is_known_failure('court_refresh', output))

    def test_returns_true_for_dcportal_connection_reset(self) -> None:
        output = (
            'montana_district_court_calendar: ERROR Page.goto: net::ERR_CONNECTION_RESET '
            'at https://dcportal.pubcourts.mt.gov/fullcourtweb/start.do\n'
            'Call log:\n'
            '  - navigating to "https://dcportal.pubcourts.mt.gov/fullcourtweb/start.do"'
        )
        self.assertTrue(job_runner._is_known_failure('court_refresh', output))

    def test_returns_true_for_coljportal_connection_reset(self) -> None:
        output = (
            'montana_colj_calendar: ERROR Page.goto: net::ERR_CONNECTION_RESET '
            'at https://coljportal.pubcourts.mt.gov/fullcourtweb/start.do\n'
            'Call log:\n'
            '  - navigating to "https://coljportal.pubcourts.mt.gov/fullcourtweb/start.do"'
        )
        self.assertTrue(job_runner._is_known_failure('court_refresh', output))

    def test_returns_true_for_waf_request_rejected_path(self) -> None:
        output = (
            'montana_colj_calendar: cases=0 events=0 filings=0\n'
            '  Unexpected page after login: Request Rejected'
        )
        self.assertTrue(job_runner._is_known_failure('court_refresh', output))

    def test_returns_true_for_mixed_known_signatures(self) -> None:
        output = (
            'montana_district_court_calendar: ERROR Page.goto: net::ERR_CONNECTION_RESET '
            'at https://dcportal.pubcourts.mt.gov/fullcourtweb/start.do\n'
            'montana_colj_calendar: ERROR Page.goto: net::ERR_CONNECTION_RESET '
            'at https://coljportal.pubcourts.mt.gov/fullcourtweb/start.do\n'
            '[2026-06-12T06:50:07+00:00] job_finish status=failed exit_code=1'
        )
        self.assertTrue(job_runner._is_known_failure('court_refresh', output))

    def test_returns_false_when_unknown_error_appears_alongside_known(self) -> None:
        output = (
            'montana_district_court_calendar: ERROR Page.goto: net::ERR_CONNECTION_RESET '
            'at https://dcportal.pubcourts.mt.gov/fullcourtweb/start.do\n'
            'sqlite3.OperationalError: database is locked\n'
            '[2026-06-12T06:50:07+00:00] job_finish status=failed exit_code=1'
        )
        self.assertFalse(job_runner._is_known_failure('court_refresh', output))

    def test_returns_false_for_unrelated_job_with_known_signature_text(self) -> None:
        output = (
            'ERROR Page.goto: net::ERR_CONNECTION_RESET '
            'at https://dcportal.pubcourts.mt.gov/fullcourtweb/start.do'
        )
        self.assertFalse(job_runner._is_known_failure('email_worker', output))


class TransientFailureTests(unittest.TestCase):
    def test_single_failure_does_not_email(self) -> None:
        conn = _make_conn()
        last_finished = _iso(_now() - timedelta(minutes=15))
        _set_state(conn, 'email_worker', last_status='ok', last_finished_at=last_finished)
        send = _alert(
            conn,
            {
                'last_status': 'ok',
                'last_finished_at': last_finished,
                'failure_streak': 0,
                'failure_started_at': None,
                'failure_alerted_at': None,
            },
        )
        send.assert_not_called()
        row = _state_row(conn, 'email_worker')
        self.assertEqual(row['failure_streak'], 1)
        self.assertIsNotNone(row['failure_started_at'])
        self.assertIsNone(row['failure_alerted_at'])
        event = conn.execute(
            "SELECT * FROM job_alert_events WHERE job_name='email_worker' AND event='failed'"
        ).fetchone()
        self.assertIsNotNone(event)
        self.assertIsNone(event['emailed_at'])

    def test_recovery_from_transient_failure_is_silent(self) -> None:
        conn = _make_conn()
        started = _iso(_now() - timedelta(minutes=5))
        _set_state(
            conn,
            'email_worker',
            last_status='failed',
            last_finished_at=_iso(_now() - timedelta(minutes=1)),
            failure_streak=1,
            failure_started_at=started,
            failure_alerted_at=None,
        )
        send = _alert(
            conn,
            {
                'last_status': 'failed',
                'last_finished_at': _iso(_now() - timedelta(minutes=1)),
                'failure_streak': 1,
                'failure_started_at': started,
                'failure_alerted_at': None,
            },
            status='ok',
        )
        send.assert_not_called()
        row = _state_row(conn, 'email_worker')
        self.assertEqual(row['failure_streak'], 0)
        self.assertIsNone(row['failure_started_at'])
        self.assertIsNone(row['failure_alerted_at'])
        recovered = conn.execute(
            "SELECT * FROM job_alert_events WHERE job_name='email_worker' AND event='recovered'"
        ).fetchone()
        self.assertIsNotNone(recovered)
        self.assertIsNone(recovered['emailed_at'])


class PersistentFailureTests(unittest.TestCase):
    def test_persistent_failure_alerts_after_delay(self) -> None:
        conn = _make_conn()
        started = _iso(_now() - timedelta(minutes=45))
        last_finished = _iso(_now() - timedelta(minutes=1))
        _set_state(
            conn,
            'email_worker',
            last_status='failed',
            last_finished_at=last_finished,
            failure_streak=1,
            failure_started_at=started,
            failure_alerted_at=None,
        )
        # The episode started on an earlier run; this run is a continuation.
        conn.execute(
            "INSERT INTO job_alert_events (job_name, event, detected_at) VALUES ('email_worker', 'failed', ?)",
            (started,),
        )
        send = _alert(
            conn,
            {
                'last_status': 'failed',
                'last_finished_at': last_finished,
                'failure_streak': 1,
                'failure_started_at': started,
                'failure_alerted_at': None,
            },
        )
        send.assert_called_once()
        self.assertIn('Scheduled job failed: email_worker', send.call_args.args[1])
        row = _state_row(conn, 'email_worker')
        self.assertEqual(row['failure_streak'], 2)
        self.assertIsNotNone(row['failure_alerted_at'])
        event = conn.execute(
            "SELECT * FROM job_alert_events WHERE job_name='email_worker' AND event='failed'"
        ).fetchone()
        self.assertIsNotNone(event['emailed_at'])

    def test_reminder_after_interval(self) -> None:
        conn = _make_conn()
        started = _iso(_now() - timedelta(hours=30))
        alerted = _iso(_now() - timedelta(hours=25))
        last_finished = _iso(_now() - timedelta(minutes=1))
        _set_state(
            conn,
            'email_worker',
            last_status='failed',
            last_finished_at=last_finished,
            failure_streak=5,
            failure_started_at=started,
            failure_alerted_at=alerted,
        )
        send = _alert(
            conn,
            {
                'last_status': 'failed',
                'last_finished_at': last_finished,
                'failure_streak': 5,
                'failure_started_at': started,
                'failure_alerted_at': alerted,
            },
        )
        send.assert_called_once()
        self.assertIn('reminder', send.call_args.args[1])

    def test_no_reminder_inside_interval(self) -> None:
        conn = _make_conn()
        alerted = _iso(_now() - timedelta(hours=1))
        last_finished = _iso(_now() - timedelta(minutes=1))
        _set_state(
            conn,
            'email_worker',
            last_status='failed',
            last_finished_at=last_finished,
            failure_streak=5,
            failure_started_at=_iso(_now() - timedelta(hours=10)),
            failure_alerted_at=alerted,
        )
        send = _alert(
            conn,
            {
                'last_status': 'failed',
                'last_finished_at': last_finished,
                'failure_streak': 5,
                'failure_started_at': _iso(_now() - timedelta(hours=10)),
                'failure_alerted_at': alerted,
            },
        )
        send.assert_not_called()
        row = _state_row(conn, 'email_worker')
        self.assertEqual(row['failure_alerted_at'], alerted)

    def test_slow_job_alerts_on_first_failure(self) -> None:
        conn = _make_conn()
        last_finished = _iso(_now() - timedelta(hours=3))
        _set_state(
            conn,
            'weekly_job',
            last_status='ok',
            last_finished_at=last_finished,
        )
        send = _alert(
            conn,
            {
                'last_status': 'ok',
                'last_finished_at': last_finished,
                'failure_streak': 0,
                'failure_started_at': None,
                'failure_alerted_at': None,
            },
            job_name='weekly_job',
        )
        send.assert_called_once()

    def test_first_run_failure_alerts_immediately(self) -> None:
        conn = _make_conn()
        send = _alert(
            conn,
            {},
            job_name='brand_new_job',
        )
        send.assert_called_once()

    def test_email_failure_leaves_alert_pending(self) -> None:
        conn = _make_conn()
        started = _iso(_now() - timedelta(minutes=45))
        last_finished = _iso(_now() - timedelta(minutes=1))
        _set_state(
            conn,
            'email_worker',
            last_status='failed',
            last_finished_at=last_finished,
            failure_streak=1,
            failure_started_at=started,
            failure_alerted_at=None,
        )
        conn.execute(
            "INSERT INTO job_alert_events (job_name, event, detected_at) VALUES ('email_worker', 'failed', ?)",
            (started,),
        )
        send = _alert(
            conn,
            {
                'last_status': 'failed',
                'last_finished_at': last_finished,
                'failure_streak': 1,
                'failure_started_at': started,
                'failure_alerted_at': None,
            },
            send_result=False,
        )
        send.assert_called_once()
        row = _state_row(conn, 'email_worker')
        self.assertIsNone(row['failure_alerted_at'])
        event = conn.execute(
            "SELECT * FROM job_alert_events WHERE job_name='email_worker' AND event='failed'"
        ).fetchone()
        self.assertIsNone(event['emailed_at'])


class RecoveryTests(unittest.TestCase):
    def test_recovery_after_alert_emails_and_clears_state(self) -> None:
        conn = _make_conn()
        started = _iso(_now() - timedelta(hours=2))
        alerted = _iso(_now() - timedelta(hours=1))
        last_finished = _iso(_now() - timedelta(minutes=1))
        _set_state(
            conn,
            'email_worker',
            last_status='failed',
            last_finished_at=last_finished,
            failure_streak=3,
            failure_started_at=started,
            failure_alerted_at=alerted,
        )
        send = _alert(
            conn,
            {
                'last_status': 'failed',
                'last_finished_at': last_finished,
                'failure_streak': 3,
                'failure_started_at': started,
                'failure_alerted_at': alerted,
            },
            status='ok',
        )
        send.assert_called_once()
        self.assertIn('Scheduled job recovered: email_worker', send.call_args.args[1])
        self.assertIn('Down for: 120 minutes', send.call_args.args[2])
        row = _state_row(conn, 'email_worker')
        self.assertEqual(row['failure_streak'], 0)
        self.assertIsNone(row['failure_started_at'])
        self.assertIsNone(row['failure_alerted_at'])


class KnownFailureTests(unittest.TestCase):
    def test_known_failure_suppressed_and_marked(self) -> None:
        conn = _make_conn()
        last_finished = _iso(_now() - timedelta(minutes=1))
        output = (
            'montana_district_court_calendar: ERROR Page.goto: net::ERR_CONNECTION_RESET '
            'at https://dcportal.pubcourts.mt.gov/fullcourtweb/start.do\n'
            'montana_colj_calendar: ERROR Page.goto: net::ERR_CONNECTION_RESET '
            'at https://coljportal.pubcourts.mt.gov/fullcourtweb/start.do\n'
            '[2026-06-12T06:50:07+00:00] job_finish status=failed exit_code=1'
        )
        send = _alert(
            conn,
            {
                'last_status': 'ok',
                'last_finished_at': last_finished,
                'failure_streak': 0,
                'failure_started_at': None,
                'failure_alerted_at': None,
            },
            job_name='court_refresh',
            output=output,
        )
        send.assert_not_called()
        event = conn.execute(
            "SELECT * FROM job_alert_events WHERE job_name='court_refresh' AND event='failed'"
        ).fetchone()
        self.assertIsNotNone(event)
        self.assertEqual(event['note'], 'known_failure')
        self.assertIsNotNone(event['emailed_at'])


if __name__ == '__main__':
    unittest.main()