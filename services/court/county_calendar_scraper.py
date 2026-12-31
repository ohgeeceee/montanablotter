"""
Montana county-published District Court hearing calendars (PDF).

Some county clerks publish their district court hearing calendar as a PDF
(Yellowstone County's ``/pubdocs/DistrictCourt/Calendar.pdf`` is one). Those
files are independent of the statewide pubcourts portal, whose Imperva WAF
rejects this host's egress IP with a 243-byte "Request Rejected" page, so they
are the working route for district-court events from this server.

PDF layout (fixed-table, one block per hearing):

    12/28/2026 9:11 AM 12/28/2026 9:11 AM          Hearing
    Bellrock, Brooke Bridgette
    DC-56-2023-0001413-IN                          - set in 12/15/26 hrg

The date/time appears twice (start/end) and the hearing type follows a wide
gap, so the three lines are parsed positionally. pdfplumber's
``layout=True`` preserves those rows; plain ``extract_text()`` does not.

Run:
    python -m services.court.county_calendar_scraper --dry-run
"""

from __future__ import annotations

import argparse
import io
import json as _json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import config
from init_db import _configure_sqlite
from services.court.tracker import (
    add_court_event,
    ensure_court_tracker_schema,
    upsert_court,
    upsert_court_case,
    upsert_court_source,
)

#: Counties that publish a current district court calendar as a PDF. Add a
#: county here only after verifying the URL returns a PDF with this layout;
#: a silent zero-row parse is treated as a source error by refresh.py.
COUNTY_CALENDAR_SOURCES = (
    {
        'key': 'yellowstone_county_district_court',
        'source_slug': 'montana-county-district-court-calendar',
        'name': 'Yellowstone County District Court Calendar',
        'court_name': 'Yellowstone County District Court',
        'court_type': 'District Court',
        'county': 'Yellowstone',
        'city': 'Billings',
        'pdf_url': 'https://www.yellowstonecountymt.gov/pubdocs/DistrictCourt/Calendar.pdf',
    },
)

_USER_AGENT = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 '
    'mtblotter-court-calendar/1.0'
)

_TIME_LINE_RE = re.compile(
    r'^\s*(\d{1,2}/\d{1,2}/\d{2,4})\s+(\d{1,2}:\d{2}\s*[AP]M)\s+'
    r'\d{1,2}/\d{1,2}/\d{2,4}\s+\d{1,2}:\d{2}\s*[AP]M\s{2,}(.+?)\s*$'
)
# County case numbers look like DC-56-2023-0001413-IN (7-digit sequence).
_CASE_RE = re.compile(r'\b([A-Z]{2,4}-\d{2}-\d{4}-\d{4,7}(?:-[A-Z]+)?)\b')
_JUDGE_RE = re.compile(r'\bfor\s+Judge\s+(.+?)\s*$', re.IGNORECASE)
_DATE_RE = re.compile(r'^(\d{1,2})/(\d{1,2})/(\d{2,4})$')
_TIME_RE = re.compile(r'^(\d{1,2}):(\d{2})\s*([AP]M)$', re.IGNORECASE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _parse_date(value: str) -> str:
    match = _DATE_RE.match((value or '').strip())
    if not match:
        return ''
    month, day, year = (int(part) for part in match.groups())
    if year < 100:
        year += 2000
    try:
        return datetime(year, month, day).date().isoformat()
    except ValueError:
        return ''


def _parse_time(value: str) -> str:
    """``9:11 AM`` -> ``09:11`` (the 24-hour form used by court_events)."""
    match = _TIME_RE.match((value or '').strip())
    if not match:
        return ''
    hour, minute, ampm = int(match.group(1)), match.group(2), match.group(3).upper()
    if ampm == 'PM' and hour != 12:
        hour += 12
    elif ampm == 'AM' and hour == 12:
        hour = 0
    return f'{hour:02d}:{minute}'


def _fetch_pdf(url: str, timeout: int = 60) -> bytes:
    request = Request(url, headers={'User-Agent': _USER_AGENT, 'Accept': 'application/pdf'})
    with urlopen(request, timeout=timeout) as response:
        content_type = (response.headers.get('Content-Type') or '').lower()
        if 'pdf' not in content_type and not url.lower().endswith('.pdf'):
            raise ValueError(f'unexpected content-type {content_type!r} for {url}')
        return response.read()


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    import pdfplumber  # imported here so --help works without the dependency

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return '\n'.join((page.extract_text(layout=True) or '') for page in pdf.pages)


def _parse_calendar(text: str) -> tuple[list[dict[str, str]], str]:
    """Return (events, judge) from the PDF's layout-preserved text."""
    events: list[dict[str, str]] = []
    judge = ''
    lines = text.splitlines()
    for index, line in enumerate(lines):
        judge_match = _JUDGE_RE.search(line)
        if judge_match:
            candidate = judge_match.group(1).strip(' ,')
            if candidate:
                judge = candidate
        time_match = _TIME_LINE_RE.match(line)
        if not time_match:
            continue
        date_raw, time_raw, event_type = (
            time_match.group(1),
            time_match.group(2),
            time_match.group(3).strip(),
        )
        # Next two non-empty lines: party name, then case number (+ note).
        cursor = index + 1
        name = ''
        case_line = ''
        while cursor < len(lines) and not lines[cursor].strip():
            cursor += 1
        if cursor < len(lines):
            name = lines[cursor].strip()
            cursor += 1
        while cursor < len(lines) and not lines[cursor].strip():
            cursor += 1
        if cursor < len(lines):
            case_line = lines[cursor].strip()
        case_match = _CASE_RE.search(case_line)
        case_number = case_match.group(1) if case_match else ''
        note = case_line[case_match.end():].strip(' -\t') if case_match else ''
        events.append(
            {
                'event_date': _parse_date(date_raw),
                'event_time': _parse_time(time_raw),
                'event_type': event_type,
                'name': name,
                'case_number': case_number,
                'note': note,
                'judge': judge,
            }
        )
    return events, judge


def _sync_one(
    conn: sqlite3.Connection,
    source: dict[str, str],
) -> dict[str, object]:
    slug = source['source_slug']
    source_id = upsert_court_source(
        conn,
        slug=slug,
        name=source['name'],
        source_url=source['pdf_url'],
        provider_type='court_calendar',
        status='active',
    )
    conn.execute(
        "UPDATE court_sources SET last_scraped_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
        (source_id,),
    )

    try:
        pdf_bytes = _fetch_pdf(source['pdf_url'])
    except (HTTPError, URLError, ValueError, TimeoutError) as exc:
        message = f'county calendar fetch failed: {exc}'
        conn.execute(
            'UPDATE court_sources SET last_error = ?, updated_at = datetime(\'now\') WHERE id = ?',
            (message[:1000], source_id),
        )
        return {
            'source_slug': slug,
            'source_id': source_id,
            'court_count': 0,
            'case_count': 0,
            'event_count': 0,
            'fetched_live': False,
            'fetch_method': 'pdf',
            'source_urls': [source['pdf_url']],
            'error': message,
        }

    try:
        text = _extract_pdf_text(pdf_bytes)
        events, _judge = _parse_calendar(text)
    except Exception as exc:  # pdfplumber errors, bad PDFs, etc.
        message = f'county calendar parse failed: {exc}'
        conn.execute(
            'UPDATE court_sources SET last_error = ?, updated_at = datetime(\'now\') WHERE id = ?',
            (message[:1000], source_id),
        )
        return {
            'source_slug': slug,
            'source_id': source_id,
            'court_count': 0,
            'case_count': 0,
            'event_count': 0,
            'fetched_live': False,
            'fetch_method': 'pdf',
            'source_urls': [source['pdf_url']],
            'error': message,
        }

    if not events:
        message = (
            f'county calendar returned 0 parseable events from {len(text.splitlines())} lines '
            f'of {source["pdf_url"]} (layout change or empty calendar)'
        )
        conn.execute(
            'UPDATE court_sources SET last_error = ?, updated_at = datetime(\'now\') WHERE id = ?',
            (message[:1000], source_id),
        )
        return {
            'source_slug': slug,
            'source_id': source_id,
            'court_count': 0,
            'case_count': 0,
            'event_count': 0,
            'fetched_live': True,
            'fetch_method': 'pdf',
            'source_urls': [source['pdf_url']],
            'error': message,
        }

    court_id = upsert_court(
        conn,
        source_id=source_id,
        slug=source['key'],
        name=source['court_name'],
        court_type=source['court_type'],
        county=source['county'],
        city=source['city'],
        portal_url=source['pdf_url'],
    )

    case_count = 0
    event_count = 0
    seen_cases: set[str] = set()
    for event in events:
        if not event['case_number'] or not event['event_date'] or not event['event_time']:
            # A block missing its case number or time is a parser artifact;
            # skip it rather than invent a row.
            continue
        if event['case_number'] not in seen_cases:
            seen_cases.add(event['case_number'])
            case_count += 1
        case_id = upsert_court_case(
            conn,
            court_id=court_id,
            case_number=event['case_number'],
            caption=event['name'] or event['case_number'],
            status='open',
            source_url=source['pdf_url'],
            external_case_id=event['case_number'],
        )
        notes = event['note']
        if event['judge']:
            judge_note = f"Judge: {event['judge']}"
            notes = f'{notes}\n{judge_note}' if notes else judge_note
        add_court_event(
            conn,
            case_id=case_id,
            event_type=event['event_type'],
            event_date=event['event_date'],
            event_time=event['event_time'],
            event_title=f"{event['event_type']} · {event['name'] or event['case_number']}",
            judge=event['judge'],
            notes=notes,
            source_url=source['pdf_url'],
        )
        event_count += 1

    if event_count > 0:
        # Only mark healthy when events were actually ingested: a 0-event run
        # (layout change, WAF, empty calendar) must not look like success.
        conn.execute(
            '''
            UPDATE court_sources
            SET last_success_at = datetime('now'), last_error = NULL, updated_at = datetime('now')
            WHERE id = ?
            ''',
            (source_id,),
        )
    else:
        conn.execute(
            'UPDATE court_sources SET last_error = ?, updated_at = datetime(\'now\') WHERE id = ?',
            ('county calendar produced 0 ingestable events', source_id),
        )

    return {
        'source_slug': slug,
        'source_id': source_id,
        'court_count': 1,
        'case_count': case_count,
        'event_count': event_count,
        'synced_at': _now_iso(),
        'fetched_live': True,
        'fetch_method': 'pdf',
        'source_urls': [source['pdf_url']],
        'upserts': event_count,
    }


def sync_montana_county_district_calendars(conn: sqlite3.Connection) -> dict[str, object]:
    """Sync every configured county-published district court calendar."""
    ensure_court_tracker_schema(conn)
    results = [_sync_one(conn, source) for source in COUNTY_CALENDAR_SOURCES]
    errors = [r for r in results if r.get('error')]
    return {
        'source_slug': 'montana_county_district_court_calendars',
        'sources_requested': len(COUNTY_CALENDAR_SOURCES),
        'results': results,
        'case_count': sum(int(r.get('case_count') or 0) for r in results),
        'event_count': sum(int(r.get('event_count') or 0) for r in results),
        'errors': len(errors),
        'ok': not errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Scrape Montana county district court calendar PDFs')
    parser.add_argument('--dry-run', action='store_true', help='Parse but do not write to DB')
    parser.add_argument('--json', action='store_true', dest='json_out', help='Print JSON summary')
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    conn = sqlite3.connect(config.DB_PATH, timeout=float(getattr(config, 'DB_TIMEOUT_SECONDS', 30)))
    conn.row_factory = sqlite3.Row
    _configure_sqlite(conn)
    try:
        result = sync_montana_county_district_calendars(conn)
        if not args.dry_run:
            conn.commit()
    finally:
        conn.close()

    if args.json_out:
        print(_json.dumps(result, indent=2, default=str))
    else:
        for source in COUNTY_CALENDAR_SOURCES:
            print(f"{source['source_slug']}: reviewed")
        print(
            f"county calendars: sources={result['sources_requested']} "
            f"cases={result['case_count']} events={result['event_count']} "
            f"errors={result['errors']}"
        )
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())