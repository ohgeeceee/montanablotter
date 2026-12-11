#!/usr/bin/env python3
"""
deer_lodge_inmate.py
====================
Anaconda-Deer Lodge County (MT) jail roster PDF.

The sheriff site publishes "Facility Roster - Detailed Info" behind a stable
DocumentCenter id whose FILENAME carries the publish date:

    https://www.adlc.us/DocumentCenter/View/248/Jail-Roster-121026-PDF

so the id is stable but the filename changes on every publish. Register the
Law Enforcement landing page and re-discover the link each run.

pdfminer interleaves the table columns, but the per-inmate block is regular:

    SURNAME, FIRST          <- name line
    <10-digit booking #>
    <race> <sex>
    <DOB>
    <cell>
    <booking date>
    <agency id>
    Charges:
    - OFFENCE TEXT
    - OFFENCE TEXT

Bond amounts float out of the column and are intentionally dropped: guessing
which inmate a trailing "$20,000.00" belongs to would put a wrong bond on a
real person.
"""
from __future__ import annotations

import io
import logging
import os
import re
import sys
from datetime import date, datetime
from urllib.parse import urljoin

import requests
from pdfminer.high_level import extract_text

_APP_ROOT = os.path.dirname(os.path.abspath(__file__))
while not os.path.isfile(os.path.join(_APP_ROOT, "config.py")):
    _parent = os.path.dirname(_APP_ROOT)
    if _parent == _APP_ROOT:
        break
    _APP_ROOT = _parent
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)
from services.ingestion.models import JailBookingRecord

logger = logging.getLogger(__name__)

LANDING_PAGE = "https://www.adlc.us/169/Law-Enforcement"
DEFAULT_SOURCE_URL = LANDING_PAGE
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_PDF_HREF_RE = re.compile(r'href=["\']([^"\']*Jail[-_ ]?Roster[^"\']*)["\']', re.I)
_NAME_RE = re.compile(r"^[A-Z][A-Z'\-\. ]{1,},\s*[A-Z][A-Za-z'\-\. ]*$")
_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_BOOKING_RE = re.compile(r"^\d{9,12}$")
_CELL_RE = re.compile(r"^[A-Z]{1,2}-\d{1,2}[A-Z]?$|^SECURE-\d+$|^HOLD", re.I)
_AGENCY_RE = re.compile(r"^\d{4}$")
_NOISE = {
    "Inmate", "Name", "-Charges", "Commanding", "Authority", "Booking", "Date",
    "Bond", "Amount", "Holding", "Agency", "#", "Race", "Sex", "Cell", "DOB",
    "Charges:", "Facility Roster - Detailed Info",
}


def _session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    return session


def _discover_pdf_url(session: requests.Session, page_url: str) -> str | None:
    try:
        resp = session.get(page_url, timeout=45)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Deer Lodge landing page fetch failed: %s", exc)
        return None
    links = [urljoin(page_url, href) for href in _PDF_HREF_RE.findall(resp.text)]
    if not links:
        logger.warning("No Jail Roster PDF link on %s", page_url)
        return None
    logger.info("Deer Lodge roster PDF: %s", links[0])
    return links[0]


def _age_from_dob(dob: str, roster_date: date | None) -> int | None:
    m = _DATE_RE.match(dob)
    if not m:
        return None
    try:
        born = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None
    today = roster_date or date.today()
    years = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return years if 0 < years < 110 else None


def _iso(value: str) -> str | None:
    m = _DATE_RE.match(value)
    if not m:
        return None
    try:
        return datetime(int(m.group(3)), int(m.group(1)), int(m.group(2))).strftime("%Y-%m-%d 00:00:00")
    except ValueError:
        return None


def _parse_pdf(pdf_bytes: bytes, source_url: str) -> list[JailBookingRecord]:
    # pdfminer splits every table cell onto its own line, which keeps the
    # per-inmate token order intact. pdfplumber's extract_text joins the whole
    # row into one string and destroys that order, so do not switch extractors.
    text = extract_text(io.BytesIO(pdf_bytes)) or ""

    roster_date = None
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})\s*\((\d{1,2}):(\d{2})\)", text)
    if m:
        try:
            roster_date = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            roster_date = None

    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln and ln not in _NOISE and not set(ln) <= {"_"}]

    starts = [i for i, ln in enumerate(lines) if _NAME_RE.match(ln)]
    records: list[JailBookingRecord] = []
    seen: set[str] = set()

    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
        name = lines[start]
        block = lines[start + 1 : end]
        if start > 0 and _NAME_RE.match(lines[start - 1]) and False:  # noqa: SIM223
            continue

        booking = next((b for b in block if _BOOKING_RE.match(b)), "")
        dates = [b for b in block if _DATE_RE.match(b)]
        cell = next((b for b in block if _CELL_RE.match(b)), "")
        agency = next((b for b in block if _AGENCY_RE.match(b)), "")
        charges = [
            re.sub(r"^-\s*", "", b).strip()
            for b in block
            if b.startswith("-") and len(b) > 3
        ]
        if not charges:
            continue
        charges = [c for c in charges if c and not c.isupper() or len(c) > 12][:20]

        dob = dates[0] if dates else ""
        booked = _iso(dates[1]) if len(dates) > 1 else None

        key = f"deer-lodge:{booking or name.upper()}"
        if key in seen:
            continue
        seen.add(key)

        # A holding agency id (4 digits) is not a name; surfacing it in charges
        # keeps the record honest about who is holding the person.
        summary = "; ".join(charges)
        if agency:
            summary = f"{summary} [holding agency {agency}]"

        records.append(
            JailBookingRecord(
                source_record_id=key,
                person_name=name,
                age=_age_from_dob(dob, roster_date),
                booking_number=booking,
                booking_at=booked,
                charges_summary=summary[:2000],
                source_url=source_url,
            )
        )

    logger.info("Parsed %d Deer Lodge records from %s", len(records), source_url)
    return records


def fetch_deer_lodge_bookings(source_url: str | None = None) -> list[JailBookingRecord]:
    session = _session()
    page = source_url or DEFAULT_SOURCE_URL
    pdf_url = page if page.lower().endswith(("-pdf", ".pdf")) else _discover_pdf_url(session, page)
    if not pdf_url:
        return []
    try:
        resp = session.get(pdf_url, timeout=90)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Deer Lodge PDF download failed: %s", exc)
        return []
    return _parse_pdf(resp.content, pdf_url)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    recs = fetch_deer_lodge_bookings(sys.argv[1] if len(sys.argv) > 1 else None)
    print(f"{len(recs)} records")
    for r in recs[:12]:
        print(f"  {r.person_name:<28} age={r.age} booked={r.booking_at} #{r.booking_number} {r.charges_summary[:60]}")
