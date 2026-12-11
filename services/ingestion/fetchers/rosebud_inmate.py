#!/usr/bin/env python3
"""
rosebud_inmate.py
==================
Rosebud County (MT) Detention Facility "Incarceration List" PDF.

The county publishes a dated PDF from its sheriff page
(https://rosebudcountymt.gov/departments/sheriff/), e.g.
``.../2026/12/Incarceration-List-120926.pdf``. The PDF is a 6-column table:

    Incarceration | Court | Age | Inmate Name | Charges | Bond Amount

pdfminer's linear text extraction interleaves the columns and is unusable, but
pdfplumber's ``extract_tables`` returns clean rows. Header rows repeat
inconsistently (the second page has none) and section labels ("COUNTY HOLDS",
"DOC HOLDS", "FEDERAL HOLDS") arrive as single-cell rows; both are rejected by
requiring a name cell shaped like ``LAST, FIRST``.

The previously configured Zuercher portal (rosebud-so-mt.zuercherportal.com)
no longer exists: every ``/api/portal`` path on it returns 404, so the PDF is
the real source.
"""
from __future__ import annotations

import io
import logging
import os
import re
import sys
from datetime import datetime
from urllib.parse import urljoin

import pdfplumber
import requests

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

BASE_SHERIFF_PAGE = "https://rosebudcountymt.gov/departments/sheriff/"
DEFAULT_SOURCE_URL = BASE_SHERIFF_PAGE
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_PDF_HREF_RE = re.compile(r'href=["\']([^"\']*Incarceration[-_ ]?List[^"\']*)["\']', re.I)
_DATE_IN_NAME_RE = re.compile(r"(\d{2})(\d{2})(\d{4})|(\d{4})-(\d{2})-(\d{2})")
_NAME_RE = re.compile(r"^[A-Z][A-Z'\-\. ]{1,},\s*[A-Z]")
SECTION_WORDS = ("COUNTY HOLDS", "DOC HOLDS", "FEDERAL HOLDS")
HEADER_WORDS = ("Incarceration", "Court", "Age", "Inmate Name", "Charges", "Bond Amount")


def _session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    return session


def _date_from_filename(url: str) -> str | None:
    """Incarceration-List-120926.pdf -> 2026-12-09 (MMDDYY)."""
    name = url.rsplit("/", 1)[-1]
    m = _DATE_IN_NAME_RE.search(name)
    if not m:
        return None
    if m.group(1):
        month, day, year = m.group(1), m.group(2), m.group(3)
    else:
        year, month, day = m.group(4), m.group(5), m.group(6)
    try:
        return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _discover_pdf_url(session: requests.Session, page_url: str) -> str | None:
    """Pick the newest Incarceration List PDF linked from the sheriff page."""
    try:
        resp = session.get(page_url, timeout=45)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Rosebud sheriff page fetch failed: %s", exc)
        return None

    links: list[str] = []
    for href in _PDF_HREF_RE.findall(resp.text):
        absolute = urljoin(page_url, href)
        if absolute not in links:
            links.append(absolute)
    if not links:
        logger.warning("No Incarceration List PDF link found on %s", page_url)
        return None
    links.sort(key=lambda u: _date_from_filename(u) or "0000-00-00")
    logger.info("Rosebud newest roster PDF: %s", links[-1])
    return links[-1]


def _clean(cell: str | None, sep: str = "; ") -> str:
    if not cell:
        return ""
    return re.sub(r"\s+", " ", cell.replace("\n", sep)).strip(" ;")


def _parse_pdf(pdf_bytes: bytes, source_url: str) -> list[JailBookingRecord]:
    records: list[JailBookingRecord] = []
    seen: set[str] = set()
    file_date = _date_from_filename(source_url)

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables() or []:
                for row in table:
                    if not row or len(row) < 4:
                        continue
                    # Names and courts wrap across lines; charges need "; "
                    # between entries because each line is a separate offence.
                    cells = [_clean(c) for c in row]
                    for i, c in enumerate(cells):
                        if _NAME_RE.match(c):
                            cells[i] = re.sub(r";\s*", " ", c)
                    name_idx = next(
                        (i for i, c in enumerate(cells) if _NAME_RE.match(c)), None
                    )
                    if name_idx is None:
                        continue
                    name = cells[name_idx]
                    if any(name.upper().startswith(w) for w in SECTION_WORDS):
                        continue
                    if any(w in name for w in HEADER_WORDS):
                        continue

                    # Column positions shift by one on headerless pages, so read
                    # relative to the name cell instead of by fixed index.
                    age = court = booked = ""
                    if name_idx >= 3:
                        age, court, booked = (
                            cells[name_idx - 1],
                            cells[name_idx - 2],
                            cells[name_idx - 3],
                        )
                    charges = cells[name_idx + 1] if len(cells) > name_idx + 1 else ""
                    bond = cells[name_idx + 2] if len(cells) > name_idx + 2 else ""

                    booked_at = None
                    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", booked)
                    if m:
                        booked_at = datetime(
                            int(m.group(3)), int(m.group(1)), int(m.group(2))
                        ).strftime("%Y-%m-%d 00:00:00")
                    elif file_date:
                        booked_at = f"{file_date} 00:00:00"

                    key = f"rosebud:{name.upper()}:{booked_at or ''}"
                    if key in seen:
                        continue
                    seen.add(key)

                    summary = charges
                    if bond:
                        summary = f"{summary} [bond {bond}]" if summary else f"[bond {bond}]"
                    if court:
                        summary = f"{summary} [{court}]" if summary else f"[{court}]"
                    records.append(
                        JailBookingRecord(
                            source_record_id=key,
                            person_name=name,
                            age=int(age) if age.isdigit() and int(age) < 110 else None,
                            booking_number="",
                            booking_at=booked_at,
                            charges_summary=summary[:2000],
                            source_url=source_url,
                        )
                    )
    logger.info("Parsed %d Rosebud records from %s", len(records), source_url)
    return records


def fetch_rosebud_bookings(source_url: str | None = None) -> list[JailBookingRecord]:
    session = _session()
    page = source_url or DEFAULT_SOURCE_URL
    pdf_url = page if page.lower().endswith(".pdf") else _discover_pdf_url(session, page)
    if not pdf_url:
        return []
    try:
        resp = session.get(pdf_url, timeout=90)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Rosebud PDF download failed: %s", exc)
        return []
    return _parse_pdf(resp.content, pdf_url)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    recs = fetch_rosebud_bookings(sys.argv[1] if len(sys.argv) > 1 else None)
    print(f"{len(recs)} records")
    for r in recs[:10]:
        print(f"  {r.person_name:<34} age={r.age} booked={r.booking_at} {r.charges_summary[:70]}")
