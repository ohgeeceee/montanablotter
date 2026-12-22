"""Tests for mixed-format record dates, backfill, /blotter ordering and display."""

import os
import re
import sqlite3
import tempfile

import app as app_module
import config
import init_db
from backfill_record_dates import backfill
from core.record_dates import (
    canonical_record_values,
    format_display_date,
    parse_record_date,
)


def _make_schema_db() -> str:
    """Fresh temp DB with the full schema, pointed at by the app/config."""
    fd, path = tempfile.mkstemp(prefix='mb-dates-', suffix='.db')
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
        (f'test-{abs(hash(date))}.pdf', county),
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


def _when_dates(html: str):
    """Extract the displayed 'When' values from the blotter template rows."""
    pattern = re.compile(
        r'blotter-row-label">When</span>\s*<div[^>]*>([^<]*)</div>', re.S
    )
    return pattern.findall(html)


class TestDateParsing:
    def test_iso_and_mdy_variants_normalize_to_iso(self):
        assert parse_record_date('2026-12-15') == ('2026-12-15', 'ok')
        assert parse_record_date('12/20/26') == ('2026-12-20', 'ok')
        assert parse_record_date('12/2/26') == ('2026-12-02', 'ok')
        assert parse_record_date('12/21/2026') == ('2026-12-21', 'ok')

    def test_one_digit_year_is_flagged_not_guessed(self):
        iso, status = parse_record_date('12/21/2')
        assert status == 'ambiguous'
        assert iso == ''
        # Original text is preserved for review, never rewritten to a guess.
        assert format_display_date('12/21/2', 'ambiguous') == '12/21/2'

    def test_invalid_and_empty_dates_are_flagged(self):
        assert parse_record_date('13/45/26') == ('', 'invalid')
        assert parse_record_date('') == ('', 'empty')
        assert parse_record_date(None) == ('', 'empty')
        assert format_display_date('', 'empty') == '—'

    def test_canonical_record_values(self):
        assert canonical_record_values('12/20/26') == ('2026-12-20', '2026-12-20', 'ok')
        assert canonical_record_values('12/21/2') == ('12/21/2', None, 'ambiguous')


class TestBackfill:
    def _old_schema_db(self) -> str:
        fd, path = tempfile.mkstemp(prefix='mb-dates-old-', suffix='.db')
        os.close(fd)
        conn = sqlite3.connect(path)
        # Pre-migration shape: no date_sort / date_parse_status columns.
        conn.execute(
            """
            CREATE TABLE records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                blotter_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                time TEXT,
                incident TEXT NOT NULL DEFAULT '',
                incident_type TEXT,
                location TEXT,
                details TEXT,
                county TEXT NOT NULL,
                officer TEXT
            )
            """
        )
        for date in ('2026-12-15', '12/20/26', '12/21/2', '13/45/26'):
            conn.execute(
                "INSERT INTO records (blotter_id, date, county, incident) VALUES (1, ?, ?, ?)",
                (date, 'Flathead', 'Test incident'),
            )
        conn.commit()
        conn.close()
        return path

    def test_backfill_migrates_canonicalizes_and_flags_without_deleting(self):
        path = self._old_schema_db()
        conn = sqlite3.connect(path)
        try:
            stats = backfill(conn, apply=True, verbose=True)
            assert stats['total'] == 4
            assert stats['updates'] == 4
            assert stats['ambiguous_or_invalid'] == 2

            columns = {row[1] for row in conn.execute('PRAGMA table_info(records)')}
            assert {'date_sort', 'date_parse_status'} <= columns

            rows = {
                row[0]: row[1:]
                for row in conn.execute(
                    'SELECT id, date, date_sort, date_parse_status FROM records ORDER BY id'
                )
            }
            assert rows[1] == ('2026-12-15', '2026-12-15', 'ok')
            assert rows[2] == ('2026-12-20', '2026-12-20', 'ok')
            # Ambiguous/invalid rows keep their raw text and a NULL sort key.
            assert rows[3] == ('12/21/2', None, 'ambiguous')
            assert rows[4] == ('13/45/26', None, 'invalid')
            assert conn.execute('SELECT COUNT(*) FROM records').fetchone()[0] == 4
        finally:
            conn.close()

    def test_backfill_is_idempotent(self):
        path = self._old_schema_db()
        conn = sqlite3.connect(path)
        try:
            backfill(conn, apply=True)
            stats = backfill(conn, apply=True)
            assert stats['updates'] == 0
            assert stats['total'] == 4
        finally:
            conn.close()


class TestProcessorWritePath:
    def test_store_parsed_pdf_writes_canonical_dates_and_flags_ambiguous(self):
        import services.blotter.processor as processor

        path = _make_schema_db()
        processor.DB_PATH = path
        fd, pdf_path = tempfile.mkstemp(prefix='mb-date-test-', suffix='.pdf')
        os.close(fd)
        try:
            parsed = {
                'county': 'Flathead',
                'incidents': [
                    {'date': '12/20/26', 'time': '10:00', 'incident_type': 'Arrest',
                     'incident': 'Arrest', 'location': 'Main St', 'details': '',
                     'cfs_number': '', 'officer': ''},
                    {'date': '12/21/2', 'time': '23:00', 'incident_type': 'Arrest',
                     'incident': 'Ambiguous date', 'location': '2nd St', 'details': '',
                     'cfs_number': '', 'officer': ''},
                    {'date': '2026-12-15', 'time': '08:00', 'incident_type': 'Arrest',
                     'incident': 'ISO date', 'location': '3rd St', 'details': '',
                     'cfs_number': '', 'officer': ''},
                ],
            }
            blotter_id = processor.store_parsed_pdf(pdf_path, parsed, county='Flathead')
            conn = sqlite3.connect(path)
            try:
                rows = conn.execute(
                    'SELECT date, date_sort, date_parse_status FROM records '
                    'WHERE blotter_id = ? ORDER BY id',
                    (blotter_id,),
                ).fetchall()
            finally:
                conn.close()
            assert rows[0] == ('2026-12-20', '2026-12-20', 'ok')
            # Ambiguous input is preserved, not guessed, and sorts last.
            assert rows[1] == ('12/21/2', None, 'ambiguous')
            assert rows[2] == ('2026-12-15', '2026-12-15', 'ok')
        finally:
            os.unlink(pdf_path)


class TestBlotterOrderingAndDisplay:
    def test_mixed_formats_ordered_by_date_and_display_formatted(self):
        path = _make_schema_db()
        # Inserted out of chronological order, including an ambiguous 1-digit year.
        _insert_record(path, '2026-12-15', '10:00:00')
        _insert_record(path, '12/20/26', '12:00:00')
        _insert_record(path, '12/21/26', '08:00:00')
        _insert_record(path, '12/21/2', '23:00:00')
        _insert_record(path, '2026-12-14', '23:00:00')

        conn = sqlite3.connect(path)
        try:
            stats = backfill(conn, apply=True)
            assert stats['updates'] > 0
        finally:
            conn.close()

        client = app_module.app.test_client()
        response = client.get('/blotter')
        assert response.status_code == 200
        html = response.get_data(as_text=True)

        dates = _when_dates(html)
        # Newest unambiguous first, ambiguous row last despite its later time.
        assert dates[:4] == [
            'Dec 21, 2026',
            'Dec 20, 2026',
            'Dec 15, 2026',
            'Dec 14, 2026',
        ]
        assert dates[-1] == '12/21/2'
        assert 'ambiguous date' in html
        # Raw MDY text is not shown raw for parseable values.
        assert '12/20/26' not in html