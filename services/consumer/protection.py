"""Consumer-protection publication gate and source registry.

The public pages only show records that pass a narrow, auditable quality gate:
a named licensee or responsible party, a board/code action, and an ISO date.
Parser artifacts such as "Montana Department", "Montana Board", or a statute
number in the effective-date column are kept in the database for operators but
are never rendered publicly.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone

GENERIC_LICENSE_NAMES = {
    'american association',
    'montana board',
    'montana department',
    'potential board',
    'the board',
}

CONSUMER_SOURCE_SEED = (
    {
        'slug': 'code-violations',
        'name': 'County code enforcement & building permits',
        'category': 'Code violations',
        'provider': 'County code compliance offices / permit systems',
        'source_url': '',
        'access_status': 'source_validation',
        'last_sync_at': None,
        'notes': (
            'County exports and permit feeds. No verified statewide export has '
            'passed the publication gate yet; city-level data can be added one '
            'jurisdiction at a time.'
        ),
    },
    {
        'slug': 'license-sanctions',
        'name': 'Professional licensing board discipline',
        'category': 'License sanctions',
        'provider': 'Montana Department of Licensing / professional boards',
        'source_url': 'https://boards.bsd.dli.mt.gov',
        'access_status': 'source_validation',
        'last_sync_at': None,
        'notes': (
            'Board orders and disciplinary decisions. Parser output without a '
            'named licensee, a board action, and an ISO date is quarantined; '
            'only verified rows are published.'
        ),
    },
    {
        'slug': 'food-inspections',
        'name': 'County food establishment inspections',
        'category': 'Food inspections',
        'provider': 'County environmental health departments',
        'source_url': (
            'https://riverstonehealth.org/inspections-permits/'
            'restaurants-inspections-licenses/'
        ),
        'access_status': 'login_gate',
        'last_sync_at': None,
        'notes': (
            'County inspection portals are session-gated or JavaScript-heavy. '
            'No anonymous public export is available at this time; a documented '
            'records request or agency-approved feed is required.'
        ),
    },
)


def ensure_consumer_source_schema(conn: sqlite3.Connection) -> None:
    """Create the consumer source registry and seed the known sources."""
    conn.execute(
        '''
        CREATE TABLE IF NOT EXISTS consumer_data_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            provider TEXT,
            source_url TEXT,
            access_status TEXT NOT NULL DEFAULT 'source_validation',
            last_sync_at TEXT,
            notes TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        '''
    )
    now = datetime.now(timezone.utc).replace(tzinfo=None).strftime('%Y-%m-%d %H:%M:%S')
    for row in CONSUMER_SOURCE_SEED:
        conn.execute(
            '''
            INSERT OR IGNORE INTO consumer_data_sources
                (slug, name, category, provider, source_url, access_status,
                 last_sync_at, notes, is_active, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ''',
            (
                row['slug'],
                row['name'],
                row['category'],
                row.get('provider'),
                row.get('source_url'),
                row['access_status'],
                row.get('last_sync_at'),
                row.get('notes'),
                now,
                now,
            ),
        )
    conn.commit()


def _iso_date(value: object) -> bool:
    text = str(value or '').strip()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        return False
    try:
        datetime.strptime(text, '%Y-%m-%d')
    except ValueError:
        return False
    return True


def is_public_ready_license_sanction(row: sqlite3.Row | dict) -> bool:
    """Return True only for a sanction with a real party, action, and date."""
    if row is None:
        return False
    name = str(row.get('name') or '').strip()
    if len(name) < 3:
        return False
    if name.casefold() in GENERIC_LICENSE_NAMES:
        return False
    if re.match(
        r'^(montana (department|board)|the board|american association|'
        r'potential board)\b',
        name,
        flags=re.IGNORECASE,
    ):
        return False
    if not str(row.get('action_taken') or '').strip():
        return False
    if not _iso_date(row.get('effective_date')):
        return False
    return True


def license_public_ready_condition() -> str:
    """Parenthesised SQL predicate matching the Python gate."""
    generic = ' AND '.join(
        f"name NOT LIKE {value!r}" for value in sorted(GENERIC_LICENSE_NAMES)
    )
    return (
        '( '
        f'{generic} '
        'AND action_taken IS NOT NULL AND TRIM(action_taken) <> \'\' '
        "AND effective_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"
        ' )'
    )


def license_public_ready_clause() -> str:
    """SQL fragment matching the Python gate (kept deliberately explicit)."""
    return 'AND ' + license_public_ready_condition()


def consumer_protection_context(conn: sqlite3.Connection) -> dict:
    """Aggregate verified consumer actions and source coverage."""
    ensure_consumer_source_schema(conn)
    sources = [
        dict(row)
        for row in conn.execute(
            '''
            SELECT id, slug, name, category, provider, source_url,
                   access_status, last_sync_at, notes, is_active
            FROM consumer_data_sources
            WHERE is_active = 1
            ORDER BY category, name
            '''
        ).fetchall()
    ]

    code_total = int(
        conn.execute('SELECT COUNT(*) AS n FROM code_violations').fetchone()['n'] or 0
    )
    all_license_total = int(
        conn.execute('SELECT COUNT(*) AS n FROM license_sanctions').fetchone()['n'] or 0
    )
    verified_license_total = int(
        conn.execute(
            f"SELECT COUNT(*) AS n FROM license_sanctions WHERE {license_public_ready_condition()}"
        ).fetchone()['n'] or 0
    )
    # Food inspection feeds are intentionally not counted until a public,
    # redistribution-safe export is available.
    food_total = 0
    verified_total = code_total + verified_license_total + food_total
    quarantined_license = max(0, all_license_total - verified_license_total)

    recent_code = conn.execute(
        '''
        SELECT
            cv.id,
            cv.violation_type,
            cv.status,
            cv.date_issued,
            cv.owner_name,
            cv.raw_address,
            pa.city,
            cv.fine_amount,
            cvs.display_name AS source_name
        FROM code_violations cv
        LEFT JOIN property_addresses pa ON pa.id = cv.property_address_id
        LEFT JOIN code_violation_sources cvs ON cvs.id = cv.source_id
        ORDER BY cv.date_issued DESC, cv.id DESC
        LIMIT 10
        '''
    ).fetchall()
    recent_license = conn.execute(
        f'''
        SELECT id, name, board, violation_type, action_taken, effective_date,
               county, license_number, source_url
        FROM license_sanctions
        WHERE {license_public_ready_condition()}
        ORDER BY effective_date DESC, id DESC
        LIMIT 10
        '''
    ).fetchall()

    return {
        'sources': sources,
        'code_total': code_total,
        'license_total': all_license_total,
        'verified_license_total': verified_license_total,
        'quarantined_license': quarantined_license,
        'food_total': food_total,
        'verified_total': verified_total,
        'recent_code': [dict(row) for row in recent_code],
        'recent_license': [dict(row) for row in recent_license],
        'generated_at': datetime.now(timezone.utc).replace(tzinfo=None).strftime(
            '%Y-%m-%d %H:%M:%S'
        ),
    }