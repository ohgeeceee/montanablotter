"""Tests for mixed-format record times, backfill, /blotter ordering and display."""

import os
import re
import sqlite3
import tempfile

import app as app_module
import config
import init_db
from backfill_record_dates import backfill as backfill_dates
from backfill_record_times import backfill as backfill_times
from core.record_times import (
    canonical_record_time_values,
    format_display_time,
    parse_record_time,
)


def _make_schema_db() -> str:
    """Fresh temp DB with the full schema, pointed at by the app/config."""
    fd, path = tempfile.mkstemp(prefix='mb-times-', suffix='.db')
    os.close(fd)
    config.DB_PATH = path
    init_db.DB_PATH = path
    app_module.config.DB_PATH = path
    init_db.init_database()
    init_db.migrate()
    return path


def _insert_record(db_path: str, date: str, time: str = '12:00:00',
                   county: str = 'Flathead', incident: str = 'Test incident') -> int:
    conn = sqlite3.connect(db_path)
    blotter_id = conn.execute(
        "INSERT INTO blotters (filename, county) VALUES (?, ?)",
        (f'test-{abs(hash(date + time))}.pdf', county),
    ).lastrowid
    conn.execute(
        "INSERT INTO records (blotter_id, date, time, county, incident, incident_type) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (blotter_id, date, time, county, incident, 'Arrest'),
    )
    conn.commit()
    record_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return record_id


def _when_times(html: str):
    """Extract the displayed time values from the blotter template rows."""
    pattern = re.compile(
        r'blotter-row-label">When</span>\s*<div[^>]*>([^<]*)</div>.*?'
        r'<div[^>]*>([^<]*)</div>',
        re.S,
    )
    return [match.group(2) for match in pattern.finditer(html)]


class TestTimeParsing:
    def test_common_formats_normalize_to_24h_sort(self):
        assert parse_record_time('07:00') == ('07:00:00', 'ok')
        assert parse_record_time('7:00 AM') == ('07:00:00', 'ok')
        assert parse_record_time('7:00 PM') == ('19:00:00', 'ok')
        assert parse_record_time('12:00 PM') == ('12:00:00', 'ok')
        assert parse_record_time('12:00 AM') == ('00:00:00', 'ok')
        assert parse_record_time('23:59:59') == ('23:59:59', 'ok')

    def test_invalid_ambiguous_and_empty_are_flagged(self):
        assert parse_record_time('0172') == ('', 'invalid')
        assert parse_record_time('24:00') == ('', 'invalid')
        assert parse_record_time('12:60') == ('', 'invalid')
        assert parse_record_time('') == ('', 'empty')
        assert parse_record_time(None) == ('', 'empty')
        # Single-digit hour with no meridiem is ambiguous, not guessed.
        assert parse_record_time('7:00') == ('', 'ambiguous')

    def test_canonical_values_and_display(self):
        assert canonical_record_time_values('7:00 PM') == ('7:00 PM', '19:00:00', 'ok')
        assert canonical_record_time_values('0172') == ('0172', None, 'invalid')
        assert format_display_time('07:00', 'ok') == '7:00 AM'
        assert format_display_time('19:00:00', 'ok') == '7:00 PM'
        assert format_display_time('23:59:59', 'ok') == '11:59:59 PM'
        assert format_display_time('0172', 'invalid') == '0172'
        assert format_display_time('', 'empty') == '—'


class TestBackfill:
    def _old_schema_db(self) -> str:
        fd, path = tempfile.mkstemp(prefix='mb-times-old-', suffix='.db')
        os.close(fd)
        conn = sqlite3.connect(path)
        conn.execute(
            """
            CREATE TABLE records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                blotter_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                time TEXT,
                county TEXT NOT NULL,
                incident TEXT NOT NULL DEFAULT ''
            )
            """
        )
        for value in ('07:00', '7:00 PM', '23:59:59', '0172', ''):
            conn.execute(
                "INSERT INTO records (blotter_id, date, time, county) "
                "VALUES (1, '2026-12-15', ?, 'Flathead')",
                (value,),
            )
        conn.commit()
        conn.close()
        return path

    def test_backfill_canonicalizes_and_flags_without_deleting(self):
        path = self._old_schema_db()
        conn = sqlite3.connect(path)
        try:
            stats = backfill_times(conn, apply=True, verbose=True)
            assert stats['total'] == 5
            assert stats['updates'] == 5
            assert stats['ambiguous_or_invalid'] == 1  # 0172; empty is separate
            assert stats['status_counts']['empty'] == 1

            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    'SELECT id, time, time_sort, time_parse_status FROM records ORDER BY id'
                )
            }
            assert rows[1] == ('07:00', '07:00:00', 'ok')
            assert rows[2] == ('7:00 PM', '19:00:00', 'ok')
            assert rows[3] == ('23:59:59', '23:59:59', 'ok')
            assert rows[4] == ('0172', None, 'invalid')
            assert rows[5] == ('', None, 'empty')
            assert conn.execute('SELECT COUNT(*) FROM records').fetchone()[0] == 5
        finally:
            conn.close()

    def test_backfill_is_idempotent(self):
        path = self._old_schema_db()
        conn = sqlite3.connect(path)
        try:
            backfill_times(conn, apply=True)
            stats = backfill_times(conn, apply=True)
            assert stats['updates'] == 0
            assert stats['total'] == 5
        finally:
            conn.close()


class TestProcessorWritePath:
    def test_store_parsed_pdf_writes_canonical_times_and_flags_invalid(self):
        import services.blotter.processor as processor

        path = _make_schema_db()
        processor.DB_PATH = path
        fd, pdf_path = tempfile.mkstemp(prefix='mb-time-test-', suffix='.pdf')
        os.close(fd)
        try:
            parsed = {
                'county': 'Flathead',
                'incidents': [
                    {'date': '2026-12-15', 'time': '7:00 AM', 'incident_type': 'Arrest',
                     'incident': 'Arrest', 'location': 'Main St', 'details': '',
                     'cfs_number': '', 'officer': ''},
                    {'date': '2026-12-16', 'time': '0172', 'incident_type': 'Arrest',
                     'incident': 'Bad time', 'location': '2nd St', 'details': '',
                     'cfs_number': '', 'officer': ''},
                ],
            }
            blotter_id = processor.store_parsed_pdf(pdf_path, parsed, county='Flathead')
            conn = sqlite3.connect(path)
            try:
                rows = conn.execute(
                    'SELECT time, time_sort, time_parse_status FROM records '
                    'WHERE blotter_id = ? ORDER BY id',
                    (blotter_id,),
                ).fetchall()
            finally:
                conn.close()
            assert rows[0] == ('7:00 AM', '07:00:00', 'ok')
            assert rows[1] == ('0172', None, 'invalid')
        finally:
            os.unlink(pdf_path)


class TestBlotterOrderingAndDisplay:
    def test_mixed_times_ordered_and_displayed(self):
        path = _make_schema_db()
        # Inserted out of order, including a 12-hour value, a seconds value,
        # and one invalid value that must sort last despite its raw text.
        _insert_record(path, '2026-12-15', '07:00')
        _insert_record(path, '2026-12-15', '7:00 PM')
        _insert_record(path, '2026-12-15', '23:59:59')
        _insert_record(path, '2026-12-15', '0172')

        conn = sqlite3.connect(path)
        try:
            assert backfill_dates(conn, apply=True)['updates'] > 0
            assert backfill_times(conn, apply=True)['updates'] > 0
        finally:
            conn.close()

        client = app_module.app.test_client()
        response = client.get('/blotter')
        assert response.status_code == 200
        html = response.get_data(as_text=True)

        # Newest time first within the date; the invalid row is last.
        assert _when_times(html) == [
            '11:59:59 PM',
            '7:00 PM',
            '7:00 AM',
            '0172',
        ]
        assert 'invalid time — needs review' in html