#!/usr/bin/env python3
"""
license_board_report_ingest.py

Parse the Montana DLI FY2024-2025 Licensing Board Report into the
license_board_statistics table. The report contains per-board complaint
summaries (new/resolved/revoked/suspended/dismissed/sanctioned/investigations
for FY24 and FY25). It is aggregate data, not individual discipline records.

Usage:
    ./venv/bin/python3 license_board_report_ingest.py \
        --db /opt/montanablotter/blotter.db

The report URL is the FY2024-2025 PDF. For a newer report, pass --pdf with the
new file or update REPORT_URL.
"""
from __future__ import annotations

import argparse
import io
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

import pdfplumber
import requests

REPORT_URL = (
    'https://boards.bsd.dli.mt.gov/_docs/licensing_board_report_2024_to_2025.pdf'
)

BOARD_KEY_BY_NAME = {
    'Board of Chiropractors': 'mt_chiropractors',
    'Board of Dentistry': 'mt_dentistry',
    'State Electrical Board': 'mt_electrical',
    'Board of Medical Examiners': 'mt_medical_examiners',
    'Board of Nursing': 'mt_nursing',
    'Board of Optometry': 'mt_optometry',
    'Board of Pharmacy': 'mt_pharmacy',
    'Board of Plumbers': 'mt_plumbers',
    'Board of Psychologists': 'mt_psychologists',
    'Board of Public Accountants': 'mt_public_accountants',
    'Board of Realty Regulation': 'mt_realty_regulation',
    'Board of Veterinary Medicine': 'mt_veterinary_medicine',
}

COMPLAINT_RE = re.compile(
    r'Complaint Summary New Resolved Revoked Suspended Dismissed Sanctioned Investigations '
    r'FY 24 (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) '
    r'FY 25 (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) (\d+)',
    re.I,
)

CREATE_TABLE = '''
CREATE TABLE IF NOT EXISTS license_board_statistics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    board_name TEXT NOT NULL,
    board_key TEXT,
    fiscal_year TEXT NOT NULL,
    new_complaints INTEGER NOT NULL,
    resolved INTEGER NOT NULL,
    revoked INTEGER NOT NULL,
    suspended INTEGER NOT NULL,
    dismissed INTEGER NOT NULL,
    sanctioned INTEGER NOT NULL,
    investigations INTEGER NOT NULL,
    source_url TEXT,
    fetched_at TEXT NOT NULL,
    UNIQUE(board_name, fiscal_year)
)
'''

CREATE_INDEX = (
    'CREATE INDEX IF NOT EXISTS idx_license_board_statistics_board '
    'ON license_board_statistics(board_key, fiscal_year)'
)


def fetch_pdf(path: str | None) -> bytes:
    if path:
        with open(path, 'rb') as fh:
            return fh.read()
    headers = {
        'User-Agent': (
            'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
            '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
        ),
    }
    resp = requests.get(REPORT_URL, headers=headers, timeout=60)
    resp.raise_for_status()
    return resp.content


def parse_report(pdf_bytes: bytes) -> list[tuple[str, list[int]]]:
    rows: list[tuple[str, list[int]]] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ''
            if 'Complaint Summary' not in text:
                continue
            flat = re.sub(r'\s+', ' ', text)
            match = COMPLAINT_RE.search(flat)
            if not match:
                continue
            head = text.split('Website:')[0].strip()
            lines = [line.strip() for line in head.splitlines() if line.strip()]
            board = lines[0] if lines else ''
            values = [int(value) for value in match.groups()]
            rows.append((board, values))
    return rows


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(CREATE_TABLE)
    conn.execute(CREATE_INDEX)


def upsert(
    conn: sqlite3.Connection,
    board: str,
    board_key: str | None,
    fiscal_year: str,
    values: list[int],
    source_url: str,
    fetched_at: str,
) -> None:
    conn.execute(
        '''
        INSERT INTO license_board_statistics
            (board_name, board_key, fiscal_year, new_complaints, resolved, revoked,
             suspended, dismissed, sanctioned, investigations, source_url, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(board_name, fiscal_year) DO UPDATE SET
            board_key = excluded.board_key,
            new_complaints = excluded.new_complaints,
            resolved = excluded.resolved,
            revoked = excluded.revoked,
            suspended = excluded.suspended,
            dismissed = excluded.dismissed,
            sanctioned = excluded.sanctioned,
            investigations = excluded.investigations,
            source_url = excluded.source_url,
            fetched_at = excluded.fetched_at
        ''',
        (
            board,
            board_key,
            fiscal_year,
            values[0],
            values[1],
            values[2],
            values[3],
            values[4],
            values[5],
            values[6],
            source_url,
            fetched_at,
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.getenv('MB_DB_PATH', 'blotter.db'))
    parser.add_argument('--pdf', help='Local report PDF; downloads REPORT_URL if omitted')
    args = parser.parse_args()

    pdf_bytes = fetch_pdf(args.pdf)
    rows = parse_report(pdf_bytes)
    if not rows:
        print('No complaint-summary rows found', file=sys.stderr)
        return 1

    fetched_at = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(args.db)
    try:
        ensure_schema(conn)
        mapped = 0
        for board, values in rows:
            board_key = BOARD_KEY_BY_NAME.get(board)
            if board_key:
                mapped += 1
            upsert(conn, board, board_key, 'FY24', values[:7], REPORT_URL, fetched_at)
            upsert(conn, board, board_key, 'FY25', values[7:], REPORT_URL, fetched_at)
        conn.commit()
    finally:
        conn.close()

    print(f'Parsed {len(rows)} board pages; mapped {mapped} to license sources; '
          f'wrote {len(rows) * 2} statistics rows to {args.db}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())