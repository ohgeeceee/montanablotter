#!/usr/bin/env python3
"""
flathead_inmate.py
==================
Fetches the Flathead County Detention Center current inmate roster from
https://apps.flathead.mt.gov/jailroster/ and parses it into booking records.

Integrates into the standard Montana Blotter jail_bookings.py pipeline.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urljoin

import requests

from services.ingestion.photos import BookingPhoto, download_photo, prepare_photo

logger = logging.getLogger(__name__)

BASE_URL = "https://apps.flathead.mt.gov/jailroster/"
DEFAULT_SOURCE_URL = BASE_URL


@dataclass(frozen=True)
class FlatheadBookingRecord:
    source_record_id: str
    person_name: str
    age: int | None
    booking_number: str
    booking_at: str | None
    charges_summary: str
    source_url: str | None = None
    photo_source_url: str | None = None
    photo: BookingPhoto | None = None


class _RosterTextExtractor(HTMLParser):
    """Convert HTML into a newline-friendly plain-text stream."""

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"br", "hr"}:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"p", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if data:
            self._parts.append(data)

    def text(self) -> str:
        text = html.unescape("".join(self._parts))
        text = text.replace("\xa0", " ")
        text = re.sub(r"\r", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text


def _text_from_html(fragment: str) -> str:
    parser = _RosterTextExtractor()
    parser.feed(fragment or "")
    text = parser.text()
    return re.sub(r"\s+", " ", text).strip()


def _fetch_html(url: str, *, timeout: int = 45) -> str:
    response = requests.get(
        url,
        timeout=timeout,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    response.raise_for_status()
    return response.text


def _flathead_extract_stat(entry_html: str, label: str) -> str:
    match = re.search(
        rf'<div class="inmate-stat">\s*(?:<h6>\s*{re.escape(label)}:\s*</h6>|<span class="stat-label">\s*{re.escape(label)}:\s*</span>)\s*<p>(.*?)</p>\s*</div>',
        entry_html,
        re.IGNORECASE | re.DOTALL,
    )
    return _text_from_html(match.group(1)) if match else ""


def _flathead_clean_charge(fragment: str) -> str:
    """Return the charge text, keeping the MCA code when the page supplies one."""
    text = _text_from_html(fragment)
    code_match = re.search(r"MCA charge code\s*([0-9][0-9-]*)", text, re.IGNORECASE)
    charge = re.split(
        r",?\s*MCA charge code\s*[0-9][0-9-]*", text, maxsplit=1, flags=re.IGNORECASE
    )[0]
    charge = charge.strip(" ,;")
    if code_match and charge:
        return f"{charge} (MCA {code_match.group(1)})"
    if code_match:
        return f"MCA {code_match.group(1)}"
    return charge


def _flathead_parse_dispositions(entry_html: str) -> list[str]:
    """Parse Flathead's per-inmate disposition list into readable charge strings.

    Each entry carries a severity tag, a court-status label, the charge text and
    (usually) an MCA charge code.  The live markup uses ``li.disposition-entry``;
    standalone ``span.disposition-description`` elements are also accepted so
    minimal fixtures still parse.
    """
    entries = re.findall(
        r'<li[^>]*class="[^"]*disposition-entry[^"]*"[^>]*>(.*?)</li>',
        entry_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not entries:
        # Legacy Flathead markup used div.disposition-entry blocks with an
        # <p class="disposition-description"> child.
        entries = re.findall(
            r'<div[^>]*class="[^"]*disposition-entry[^"]*"[^>]*>(.*?)</div>',
            entry_html,
            re.IGNORECASE | re.DOTALL,
        )
    if not entries:
        entries = re.findall(
            r'<span[^>]*class="[^"]*disposition-description[^"]*"[^>]*>(.*?)</span>',
            entry_html,
            re.IGNORECASE | re.DOTALL,
        )

    charges: list[str] = []
    for entry in entries:
        is_legacy = bool(
            re.search(
                r'<p[^>]*class="[^"]*disposition-description[^"]*"',
                entry,
                re.IGNORECASE,
            )
        )
        if is_legacy:
            status_match = re.search(
                r'<h6[^>]*class="[^"]*disposition[^"]*"[^>]*>(.*?)</h6>',
                entry,
                re.IGNORECASE | re.DOTALL,
            )
            description_match = re.search(
                r'<p[^>]*class="[^"]*disposition-description[^"]*"[^>]*>(.*?)</p>',
                entry,
                re.IGNORECASE | re.DOTALL,
            )
            severity_match = None
            severity_class = re.search(r"severity-(f|m|other)\b", entry, re.IGNORECASE)
            if severity_class:
                severity = {
                    "f": "Felony",
                    "m": "Misdemeanor",
                    "other": "Other",
                }.get(severity_class.group(1).lower(), "")
            else:
                severity = ""
        else:
            status_match = re.search(
                r'<span[^>]*class="[^"]*disposition-status[^"]*"[^>]*>(.*?)<span[^>]*class="[^"]*disposition-description',
                entry,
                re.IGNORECASE | re.DOTALL,
            )
            if not status_match:
                status_match = re.search(
                    r'<span[^>]*class="[^"]*disposition-status[^"]*"[^>]*>(.*?)</span>',
                    entry,
                    re.IGNORECASE | re.DOTALL,
                )
            description_match = re.search(
                r'<span[^>]*class="[^"]*disposition-description[^"]*"[^>]*>(.*)</span>',
                entry,
                re.IGNORECASE | re.DOTALL,
            )
            severity_match = re.search(
                r'<span[^>]*class="[^"]*severity-tag[^"]*"[^>]*>(.*?)</span>',
                entry,
                re.IGNORECASE | re.DOTALL,
            )
            severity = _text_from_html(severity_match.group(1)) if severity_match else ""

        status = _text_from_html(status_match.group(1)) if status_match else ""
        status = re.sub(r"^Court status:\s*", "", status, flags=re.IGNORECASE).strip()
        status = re.sub(
            r"^[\s\u00a0&#8679;]*", "", status
        ).strip()
        description = (
            _flathead_clean_charge(description_match.group(1))
            if description_match
            else ""
        )
        parts = [part for part in (severity, status, description) if part]
        if parts:
            charges.append(" | ".join(parts))
    return charges


def _parse_flathead_roster(page_html: str, source_url: str) -> list[FlatheadBookingRecord]:
    records: list[FlatheadBookingRecord] = []
    entry_matches = re.findall(
        r'(?:<article\s+class="inmate-entry"\s*>(.*?)</article>|<div class="inmate-entry">\s*(.*?)<div class="inmate-entry-footer"></div>\s*</div>)',
        page_html,
        re.IGNORECASE | re.DOTALL,
    )
    entry_matches = [next((part for part in match if part), "") for match in entry_matches]

    for entry_html in entry_matches:
        name_match = re.search(
            r'<div class="inmate-name">\s*<h2[^>]*>(.*?)</h2>',
            entry_html,
            re.IGNORECASE | re.DOTALL,
        )
        if not name_match:
            continue

        raw_name = _text_from_html(name_match.group(1))
        if "," in raw_name:
            last_name, first_name = [part.strip() for part in raw_name.split(",", 1)]
            person_name = f"{last_name.title()}, {first_name.title()}"
        else:
            person_name = raw_name.title()

        age_value = _flathead_extract_stat(entry_html, "Age")
        age = int(age_value) if age_value.isdigit() else None

        mugshot_match = re.search(
            r"url\('images/inmates/([^']+)'\)",
            entry_html,
            re.IGNORECASE,
        )
        booking_number = ""
        photo_source_url = None
        if mugshot_match:
            image_filename = mugshot_match.group(1).strip()
            booking_number = re.sub(r"\.[A-Za-z0-9]+$", "", image_filename).strip()
            photo_source_url = urljoin(
                source_url,
                f"images/inmates/{quote(image_filename, safe='')}",
            )

        pin_value = _flathead_extract_stat(entry_html, "PIN")
        if not booking_number:
            booking_number = pin_value

        charges = _flathead_parse_dispositions(entry_html)
        meta: list[str] = []
        bail = _flathead_extract_stat(entry_html, "Total Bail")
        court_date = _flathead_extract_stat(entry_html, "Court Date")
        if bail:
            meta.append(f"Total Bail: {bail}")
        if court_date:
            meta.append(f"Court Date: {court_date}")
        charges_summary = (
            "; ".join(meta + charges[:5])
            if (meta or charges)
            else "Charge details available on the official Flathead County inmate page."
        )

        source_record_id = booking_number or pin_value or person_name.lower().replace(" ", "-")
        records.append(
            FlatheadBookingRecord(
                source_record_id=source_record_id,
                person_name=person_name,
                age=age,
                booking_number=booking_number or pin_value,
                booking_at=None,
                charges_summary=charges_summary,
                source_url=source_url,
                photo_source_url=photo_source_url,
            )
        )

    return records


def _attach_photos(
    records: list[FlatheadBookingRecord],
    max_workers: int = 6,
) -> list[FlatheadBookingRecord]:
    """Download each roster entry's booking image and attach a normalized photo.

    A failed image download must not sink the roster: the booking record is
    still valid without a photo, so failures are counted and logged.
    """
    pending = [r for r in records if r.photo_source_url and r.photo is None]
    if not pending:
        return records

    def fetch(record: FlatheadBookingRecord) -> tuple[str, BookingPhoto | None]:
        try:
            raw = download_photo(record.photo_source_url or "")
        except Exception:  # noqa: BLE001 - one bad image must not sink the roster
            raw = None
        if raw is None:
            return record.source_record_id, None
        return record.source_record_id, prepare_photo(raw, record.photo_source_url)

    photos: dict[str, BookingPhoto | None] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for key, photo in pool.map(fetch, pending):
            photos[key] = photo

    missing = sum(1 for photo in photos.values() if photo is None)
    if missing:
        logger.warning(
            "Flathead: %d of %d booking images unavailable", missing, len(pending)
        )
    return [
        replace(record, photo=photos.get(record.source_record_id) or record.photo)
        for record in records
    ]


def fetch_flathead_bookings(source_url: str | None = None) -> list:
    """Fetch current Flathead County inmate roster and return parsed records."""
    url = (source_url or DEFAULT_SOURCE_URL).rstrip("/") + "/?report=inmates&sort=lastname"
    page_html = _fetch_html(url)
    records = _parse_flathead_roster(page_html, source_url or DEFAULT_SOURCE_URL)
    return _attach_photos(records)
