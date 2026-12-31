import tempfile
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import services.ops.watchdog as watchdog
from services.ops.watchdog import MonitoredJob, MonitoredStateJob, _check_job


class WatchdogFirstRunTests(unittest.TestCase):
    def test_missing_log_is_not_due_only_before_first_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            due = datetime(2026, 10, 1, 6, 15, tzinfo=timezone.utc)
            job = MonitoredJob('seasonal', Path(directory) / 'job.log',
                               2256, 'seasonal', due)
            self.assertEqual(_check_job(job, due - timedelta(seconds=1))['status'], 'not_due')
            self.assertEqual(_check_job(job, due)['status'], 'missing')
            self.assertEqual(_check_job(job, due + timedelta(days=1))['status'], 'missing')
            ordinary = MonitoredJob('daily', job.log_path, 26, 'daily')
            self.assertEqual(_check_job(ordinary, due)['status'], 'missing')

    def test_recent_failed_run_is_not_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = str(Path(directory) / 'state.db')
            now = datetime.now(timezone.utc)
            with sqlite3.connect(db_path) as conn:
                conn.execute('''CREATE TABLE scheduled_job_state
                    (job_name TEXT, last_finished_at TEXT, last_status TEXT,
                     last_exit_code INTEGER)''')
                conn.execute('INSERT INTO scheduled_job_state VALUES (?, ?, ?, ?)',
                             ('missoula_public_report', now.isoformat(), 'failed', 1))
            job = MonitoredStateJob('missoula_public_report', 2, 'hourly')
            with patch.object(watchdog.config, 'DB_PATH', db_path):
                self.assertEqual(watchdog._check_state_job(job, now)['status'], 'error')
                with sqlite3.connect(db_path) as conn:
                    conn.execute("UPDATE scheduled_job_state SET last_status='ok', last_exit_code=0")
                self.assertEqual(watchdog._check_state_job(job, now)['status'], 'ok')


class StateJobLogEvidenceTests(unittest.TestCase):
    def test_missoula_state_job_points_at_its_log(self):
        job = next(j for j in watchdog.STATE_JOBS if j.name == 'missoula_public_report')
        self.assertEqual(job.log_path, watchdog.ROOT / 'logs' / 'missoula_fetcher.log')

    def test_state_job_includes_log_mtime_and_last_job_finish(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'missoula_fetcher.log'
            log_path.write_text(
                '[2026-12-29T15:00:00+00:00] job_finish status=failed exit_code=1\n'
                '[2026-12-29T16:00:00+00:00] job_finish status=ok exit_code=0\n',
                encoding='utf-8',
            )
            now = datetime(2026, 12, 29, 16, 5, tzinfo=timezone.utc)
            db_path = str(Path(directory) / 'state.db')
            with sqlite3.connect(db_path) as conn:
                conn.execute('''CREATE TABLE scheduled_job_state
                    (job_name TEXT, last_finished_at TEXT, last_status TEXT,
                     last_exit_code INTEGER)''')
                conn.execute(
                    'INSERT INTO scheduled_job_state VALUES (?, ?, ?, ?)',
                    ('missoula_public_report', (now - timedelta(hours=1)).isoformat(),
                     'failed', 1),
                )
            job = MonitoredStateJob(
                'missoula_public_report', 2, 'hourly', log_path=log_path
            )
            with patch.object(watchdog.config, 'DB_PATH', db_path):
                check = watchdog._check_state_job(job, now)

        self.assertEqual(check['log_path'], str(log_path))
        self.assertIsNotNone(check['log_mtime'])
        self.assertEqual(check['log_last_finish_at'], '2026-12-29T16:00:00Z')
        self.assertEqual(check['log_last_finish_status'], 'ok')
        self.assertEqual(check['log_last_finish_exit_code'], 0)
        # The state row is still the authority for last_status/last_exit_code;
        # the log only supplies where to look and how fresh it is.
        self.assertEqual(check['last_status'], 'failed')
        self.assertEqual(check['exit_code'], 1)
        self.assertEqual(check['status'], 'error')

    def test_state_job_reports_missing_log_without_hiding_state(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'absent.log'
            now = datetime(2026, 12, 29, 16, 5, tzinfo=timezone.utc)
            db_path = str(Path(directory) / 'state.db')
            with sqlite3.connect(db_path) as conn:
                conn.execute('''CREATE TABLE scheduled_job_state
                    (job_name TEXT, last_finished_at TEXT, last_status TEXT,
                     last_exit_code INTEGER)''')
                conn.execute(
                    'INSERT INTO scheduled_job_state VALUES (?, ?, ?, ?)',
                    ('missoula_public_report', now.isoformat(), 'ok', 0),
                )
            job = MonitoredStateJob('missoula_public_report', 2, 'hourly', log_path=log_path)
            with patch.object(watchdog.config, 'DB_PATH', db_path):
                check = watchdog._check_state_job(job, now)

        self.assertEqual(check['log_path'], str(log_path))
        self.assertIsNone(check['log_mtime'])
        self.assertIsNone(check['log_last_finish_at'])
        self.assertEqual(check['status'], 'ok')