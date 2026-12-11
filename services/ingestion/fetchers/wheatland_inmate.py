#!/usr/bin/env python3
"""
wheatland_inmate.py
===================
Wheatland County (MT) "Inmate Roster" PDF.

The sheriff page (https://wheatlandcomt.gov/departments/sheriffs-office/) links
a dated PDF such as
``/wp-content/uploads/2026/12/Inmate-Roster-2026-1207.pdf``. Document layout:

    Wheatland County Jail Inmate Roster
    12-08-26
    •  Clark, Zane Zacharay - Bonding Date: 12/07/2026 - Agency: P&P
    o  61-8-1002(1)(a)[1st] - Driving Under The Influence ... - 1st Offense
    ▪  Bond - Cash Only, $885.00
    o  P&P Hold warrant
    •  Gonzalez, Pablo - Bonding Date: 11/01/2026 - Agency: Meagher County SO

Bullets mark inmates, "o" marks a charge, the small-square glyph marks a bond
line. pdfminer keeps that structure one-line-per-item; pdfplumber merges rows.

The previously registered Zuercher portal does not exist (every /api/portal path
404s), so the PDF is the real source.
"""
from __future__ import annotations

import io
import logging
import os
import re
import sys
from datetime import datetime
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

LANDING_PAGE = "https://wheatlandcomt.gov/departments/sheriffs-office/"
DEFAULT_SOURCE_URL = LANDING_PAGE
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_PDF_HREF_RE = re.compile(r'href=["\']([^"\']*Inmate[-_ ]?Roster[^"\']*)["\']', re.I)
_NAME_LINE_RE = re.compile(
    r"[•\u2022]\s*(?P<name>[^•\-\u2013]+?)\s*[-\u2013]\s*(?:Book|Bond)ing Date\s*:?\s*"
    r"(?P<date>\d{1,2}/\d{1,2}/\d{4})\s*[-\u2013]?\s*Agency\s*:\s*(?P<agency>.*)$",
    re.I,
)
_CHARGE_RE = re.compile(r"^\s*(?:o|O)\s+(?P<charge>.+)$")
_BOND_RE = re.compile(r"^\s*[\u25aa\u00b7\u2022]\s*Bond\s*[-\u2013]?\s*(?P<bond>.+)$")


def _session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    return session


def _discover_pdf_url(session: requests.Session, page_url: str) -> str | None:
    try:
        resp = session.get(page_url, timeout=45)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Wheatland sheriff page fetch failed: %s", exc)
        return None
    links = [urljoin(page_url, h) for h in _PDF_HREF_RE.findall(resp.text)]
    if not links:
        logger.warning("No Inmate Roster PDF link on %s", page_url)
        return None
    # Filenames carry YYYY-MMDD; newest sorts last.
    links.sort(key=lambda u: re.sub(r"\D", "", u.rsplit("/", 1)[-1])[-8:] or "0")
    logger.info("Wheatland newest roster PDF: %s", links[-1])
    return links[-1]


def _iso_date(value: str) -> str | None:
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", value or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(3)), int(m.group(1)), int(m.group(2))).strftime(
            "%Y-%m-%d 00:00:00"
        )
    except ValueError:
        return None


def _parse_pdf(pdf_bytes: bytes, source_url: str) -> list[JailBookingRecord]:
    text = extract_text(io.BytesIO(pdf_bytes)) or ""
    records: list[JailBookingRecord] = []
    seen: set[str] = set()
    current: dict | None = None

    def flush() -> None:
        if not current or not current["charges"]:
            return
        key = f"wheatland:{current['name'].upper()}:{current['booked'] or ''}"
        if key in seen:
            return
        seen.add(key)
        summary = "; ".join(dict.fromkeys(current["charges"]))
        if current["bond"]:
            summary = f"{summary} [bond {current['bond']}]"
        if current["agency"]:
            summary = f"{summary} [agency {current['agency']}]"
        records.append(
            JailBookingRecord(
                source_record_id=key,
                person_name=current["name"],
                age=None,
                booking_number="",
                booking_at=current["booked"],
                charges_summary=summary[:2000],
                source_url=source_url,
            )
        )

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _NAME_LINE_RE.search(line)
        if m:
            flush()
            current = {
                "name": re.sub(r"\s+", " ", m.group("name")).strip(" ,-–"),
                "booked": _iso_date(m.group("date")),
                "agency": re.sub(r"\s+", " ", m.group("agency")).strip(),
                "charges": [],
                "bond": "",
            }
            continue
        if current is None:
            continue
        bond = _BOND_RE.match(line)
        if bond:
            current["bond"] = (current["bond"] + "; " + bond.group("bond").strip()).strip("; ")
            continue
        charge = _CHARGE_RE.match(line)
        if charge:
            value = re.sub(r"\s+", " ", charge.group("charge")).strip()
            if value and value not in {"o"}:
                current["charges"].append(value)
    flush()

    logger.info("Parsed %d Wheatland records from %s", len(records), source_url)
    return records


def fetch_wheatland_bookings(source_url: str | None = None) -> list[JailBookingRecord]:
    session = _session()
    page = source_url or DEFAULT_SOURCE_URL
    pdf_url = page if page.lower().endswith(".pdf") else _discover_pdf_url(session, page)
    if not pdf_url:
        return []
    try:
        resp = session.get(pdf_url, timeout=90)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Wheatland PDF download failed: %s", exc)
        return []
    return _parse_pdf(resp.content, pdf_url)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    recs = fetch_wheatland_bookings(sys.argv[1] if len(sys.argv) > 1 else None)
    print(f"{len(recs)} records")
    for r in recs[:10]:
        print(f"  {r.person_name:<34} booked={r.booking_at} {r.charges_summary[:80]}")
