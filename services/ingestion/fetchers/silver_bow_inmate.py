#!/usr/bin/env python3
"""
silver_bow_inmate.py
====================
Fetches Butte-Silver Bow (MT) inmate offense list PDF from the detention page,
converts the scanned pages to images, OCRs them, and parses the text into
JailBookingRecords.
"""
from __future__ import annotations

import html
import io
import logging
import re
import sys
from datetime import datetime
from html.parser import HTMLParser
from typing import Iterable
from urllib.parse import urljoin

import requests
import urllib3
from pdf2image import convert_from_bytes
import pytesseract

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
import os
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

BASE_URL = "https://www.co.silverbow.mt.us/3274/Detention-Center/"
DEFAULT_SOURCE_URL = BASE_URL


class _AnchorCollector(HTMLParser):
    """Collect all <a> tags with their href and text content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        attr_map = {name.lower(): (value or "") for name, value in attrs}
        href = attr_map.get("href", "")
        if not href:
            return
        self._current = {"href": href.strip()}
        self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._current is None:
            return
        self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or self._current is None:
            return
        text = " ".join(part.strip() for part in self._text_parts if part and part.strip())
        item = {
            "href": self._current.get("href", ""),
            "text": html.unescape(text).strip(),
        }
        self.items.append(item)
        self._current = None
        self._text_parts = []


UA = "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com)"


def _discover_pdf_urls(session: requests.Session, base_url: str = BASE_URL) -> list[str]:
    """Scrape the Silver Bow detention page for every current roster PDF link."""
    logger.info("Fetching Silver Bow detention page: %s", base_url)
    try:
        resp = session.get(base_url, timeout=75, verify=False, headers={"User-Agent": UA})
        resp.raise_for_status()
        page_html = resp.text
    except requests.exceptions.RequestException:
        logger.warning("Direct Silver Bow page fetch failed; trying curl fallback", exc_info=True)
        import subprocess
        result = subprocess.run(
            ["curl", "-L", "-sS", "--max-time", "90", "-A", UA, base_url],
            capture_output=True,
            text=True,
            timeout=100,
            check=True,
        )
        page_html = result.stdout

    parser = _AnchorCollector()
    parser.feed(page_html)

    candidates: list[tuple[str, str]] = []
    for item in parser.items:
        href = item["href"]
        text = item["text"]
        if not href:
            continue
        combined = f"{text} {href}".lower()
        if not any(k in combined for k in ["jail roster", "inmate roster", "inmate offense", "documentcenter"]):
            continue
        full_url = urljoin(base_url, href)
        candidates.append((full_url, text))

    if not candidates:
        logger.warning("No jail roster PDF found on Silver Bow detention page")
        return None

    candidates.sort(key=lambda x: ("jail roster" in x[1].lower(), "documentcenter" in x[0].lower(), len(x[0])), reverse=True)
    # The county can post more than one roster per day (e.g. a short AM list and
    # a longer "with Statute" list). Return every candidate so the caller can
    # merge them instead of silently using the first/shortest document.
    urls: list[str] = []
    for url, _text in candidates:
        if url not in urls:
            urls.append(url)
    logger.info("Discovered %d Silver Bow roster PDF(s): %s", len(urls), urls)
    return urls


def _download_pdf(session: requests.Session, url: str) -> bytes:
    try:
        resp = session.get(url, timeout=120, verify=False, headers={"User-Agent": UA})
        resp.raise_for_status()
        content = resp.content
        content_type = resp.headers.get("Content-Type", "").lower()
    except requests.exceptions.RequestException:
        logger.warning("Direct Silver Bow PDF fetch failed; trying curl fallback", exc_info=True)
        import subprocess
        result = subprocess.run(
            ["curl", "-L", "-sS", "--max-time", "150", "-A", UA, url],
            capture_output=True,
            timeout=160,
            check=True,
        )
        content = result.stdout
        content_type = "application/pdf"
    if "text/html" in content_type or b"<!DOCTYPE html" in content[:256].lower():
        raise RuntimeError(f"Expected PDF but received HTML from {url}")
    if len(content) < 512:
        raise RuntimeError(f"PDF from {url} is unusually small ({len(content)} bytes)")
    return content


def _ocr_pdf(pdf_bytes: bytes, dpi: int = 150) -> str:
    """Convert PDF pages to images and OCR them with Tesseract."""
    logger.info("OCRing Silver Bow PDF at %d dpi", dpi)
    images = convert_from_bytes(pdf_bytes, dpi=dpi)
    texts: list[str] = []
    for idx, image in enumerate(images):
        logger.debug("OCR page %d", idx + 1)
        text = pytesseract.image_to_string(image)
        texts.append(text)
    return "\n".join(texts)


def _normalize_date(value: str) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    for fmt in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


# A roster header can appear as "Book#: 26-1273 Name: ONSTAD, JOANN M" or with
# the name on the following line, and the OCR sometimes writes "Book#;" or
# "Booking #:". Both the 28-page "with Statute" list and the 9-page short list
# use one of these shapes, so the header state machine handles both.
_BOOK_HDR_RE = re.compile(r"Book(?:ing)?\s*#?\s*:?\s*(\d{2}-\d+)", re.I)
_NAME_FIELD_RE = re.compile(r"Name\s*:\s*(.+?)(?:\s+Name\s*ID:|\s+Rel\.?\s*Dt:|$)", re.I)
_CHARGE_TAIL_RE = re.compile(r"^(.*?)\s+(\d{1,2}/\d{1,2}/\d{2,4})\s+(\d+)\s*$")
_STATUTE_LINE_RE = re.compile(
    r"^\s*(?:\d{2,3}-[0-9][^\s]{0,60}|ZZZ[^ \n]{0,24}|Not\s+IBR[^\n]{0,24})"
)
_PAGE_NOISE_RE = re.compile(
    r"^\s*(?:Page\s+\d+\s+of\s+\d+|rpileiol\S*|Current\s+Inmate\s+Offense\s+List.*"
    r"|Inmate\s+Offense\s+List.*|Butte-Silver\s+Bow.*|Department\s*$)",
    re.I,
)


def _clean_name(value: str) -> str:
    text = re.sub(r"\s+", " ", (value or "")).strip()
    text = re.split(r"\s+Name\s*ID\s*:|\s+Rel\.?\s*Dt\s*:|,\s*\w+\s*$", text, flags=re.I)[0]
    return text.strip(" ;").title()


def _clean_charge(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip(" ;")


def _parse_roster_text(pdf_text: str, source_url: str) -> list[JailBookingRecord]:
    """Parse OCR text from a Silver Bow inmate offense list PDF.

    Handles both published layouts: the multi-page "with Statute" list (charge
    rows carry a date and day count) and the short list (charge rows have no
    dates, so a booking's date stays null). Headers may put the name on the
    same line or the line after ``Book#:``.
    """
    records: list[JailBookingRecord] = []
    seen_ids: set[str] = set()
    current: dict | None = None
    pending_booking: str | None = None
    pending_name: str | None = None
    block: list[str] | None = None

    def flush_current() -> None:
        nonlocal current, block
        if current is None:
            return
        person_name = current["person_name"]
        booking_number = current["booking_number"]
        dates = current["dates"]
        charges = current["charges"]
        booking_at = max(dates) if dates else None
        charges_summary = (
            "; ".join(charges)
            if charges
            else "Charge details available on the official Silver Bow inmate roster."
        )
        # Key on the booking number, not the name/date combination: the same
        # booking can appear in both published documents and its charge list
        # changes, so a date or name in the key would orphan the existing row.
        source_record_id = (
            f"silver_bow:SB:{booking_number}" if booking_number
            else f"silver_bow:{person_name.lower().replace(' ', '-')}:{booking_at or ''}"
        )
        if source_record_id not in seen_ids:
            seen_ids.add(source_record_id)
            records.append(
                JailBookingRecord(
                    source_record_id=source_record_id,
                    person_name=person_name,
                    age=None,
                    booking_number=booking_number,
                    booking_at=booking_at,
                    charges_summary=charges_summary,
                    source_url=source_url,
                )
            )
        current = None
        block = None

    for raw in pdf_text.splitlines():
        line = raw.strip()
        if not line or _PAGE_NOISE_RE.match(line):
            continue

        header = _BOOK_HDR_RE.search(line[:120])
        if header and "book" in line[:40].lower():
            flush_current()
            pending_booking = header.group(1)
            pending_name = None
            block = None
            name_field = _NAME_FIELD_RE.search(line)
            if name_field:
                pending_name = _clean_name(name_field.group(1))
            continue

        if current is None:
            created = False
            if pending_booking and pending_name:
                current = {
                    "booking_number": pending_booking,
                    "person_name": pending_name,
                    "charges": [],
                    "dates": [],
                }
                pending_booking = None
                pending_name = None
                block = None
                created = True
            elif pending_booking:
                name_field = _NAME_FIELD_RE.search(line)
                if name_field and not re.search(r"Name\s*ID\s*:", name_field.group(1), re.I):
                    candidate = _clean_name(name_field.group(1))
                    if candidate and not candidate.isdigit():
                        pending_name = candidate
                        current = {
                            "booking_number": pending_booking,
                            "person_name": candidate,
                            "charges": [],
                            "dates": [],
                        }
                        pending_booking = None
                        block = None
                        created = True
            if not created:
                continue
            # Fall through: the line that carried the name may itself be the
            # first charge row (as in the test fixtures).

        tail = _CHARGE_TAIL_RE.match(line)
        if tail:
            head = tail.group(1).strip()
            charge_text = " ".join(block + [head]) if block else head
            current["charges"].append(_clean_charge(charge_text))
            date = _normalize_date(tail.group(2))
            if date:
                current["dates"].append(date)
            block = None
            continue

        if _STATUTE_LINE_RE.match(line):
            if block is not None:
                current["charges"].append(_clean_charge(" ".join(block)))
            block = [line]
            continue

        if block is not None:
            block.append(line)

    flush_current()
    logger.info("Parsed %d Silver Bow records", len(records))
    return records


def fetch_silver_bow_bookings(source_url: str | None = None) -> list[JailBookingRecord]:
    """Fetch and parse every Butte-Silver Bow roster PDF via OCR.

    The county sometimes publishes more than one roster document for the same
    day (a short list and a fuller "with Statute" list). Each is parsed and
    merged by booking number, preferring the record with more charge detail or
    a booking date, so no one is dropped because they only appeared in the
    other document.
    """
    target = source_url or DEFAULT_SOURCE_URL
    session = requests.Session()
    pdf_urls = _discover_pdf_urls(session, target)
    if not pdf_urls:
        return []

    merged: dict[str, JailBookingRecord] = {}
    for pdf_url in pdf_urls:
        try:
            pdf_bytes = _download_pdf(session, pdf_url)
            pdf_text = _ocr_pdf(pdf_bytes, dpi=120)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Silver Bow PDF %s failed: %s", pdf_url, exc)
            continue
        records = _parse_roster_text(pdf_text, pdf_url)
        logger.info("Silver Bow %s: parsed %d records", pdf_url, len(records))
        for record in records:
            key = record.booking_number or record.source_record_id
            current = merged.get(key)
            if current is None:
                merged[key] = record
                continue

            def _rank(item: JailBookingRecord) -> tuple[int, int]:
                return (len(item.charges_summary or ""), bool(item.booking_at))

            if _rank(record) > _rank(current):
                merged[key] = record

    logger.info("Silver Bow merged %d unique bookings from %d PDF(s)", len(merged), len(pdf_urls))
    return list(merged.values())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    recs = fetch_silver_bow_bookings()
    print(f"Fetched {len(recs)} records")
    for r in recs:
        print(r)
