"""Generic roster scraper.

Two adapters:
- HTMLTableRosterScraper: scrapes a public-facing HTML table.
- PDFTextRosterScraper: downloads a PDF and extracts a roster from its text
  using a per-county regex (each county's PDF layout differs).

Both produce ``JailBookingRecord`` instances compatible with
``services.ingestion.jail_bookings``.

Why this exists:
The 24 enabled jail_booking_sources include 11 counties with
"no automated county adapter has been added yet" in their notes.
Rather than 11 hand-rolled scrapers, this module provides two generic
patterns; counties that don't fit either pattern (JS-rendered rosters,
CivicPlus 403s, Zuercher portals without a public API) stay flagged
in the DB until a different approach lands.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Callable, Iterable
from urllib.parse import urljoin

import requests

from services.ingestion.models import JailBookingRecord

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# HTML table parsing
# ---------------------------------------------------------------------------


class _TableParser(HTMLParser):
    """Stripped-down table parser that yields rows of cell text.

    Skips nested tables, normalizes whitespace, preserves link hrefs
    on <a> tags (so detail URLs can be extracted).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_table = 0
        self._in_row = False
        self._in_cell = False
        self._cell_parts: list[str] = []
        self._cell_hrefs: list[str] = []
        self._row_cells: list[str] = []
        self._row_hrefs: list[str] = []
        self.rows: list[list[str]] = []
        self.hrefs: list[list[str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "table":
            self._in_table += 1
        elif self._in_table == 1 and tag == "tr":
            self._in_row = True
            self._row_cells = []
            self._row_hrefs = []
        elif self._in_row and tag in {"td", "th"}:
            self._in_cell = True
            self._cell_parts = []
            self._cell_hrefs = []
        elif self._in_cell and tag == "a":
            href = next((v for k, v in attrs if k.lower() == "href"), None)
            if href:
                self._cell_hrefs.append(href)

    def handle_data(self, data: str) -> None:
        if self._in_cell and data:
            self._cell_parts.append(data.strip())

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"td", "th"} and self._in_cell:
            self._in_cell = False
            text = " ".join(self._cell_parts).strip()
            self._row_cells.append(text)
            self._row_hrefs.append(self._cell_hrefs[-1] if self._cell_hrefs else "")
        elif tag == "tr" and self._in_row:
            self._in_row = False
            if self._row_cells:
                self.rows.append(self._row_cells)
                self.hrefs.append(self._row_hrefs)
        elif tag == "table" and self._in_table > 0:
            self._in_table -= 1


def parse_html_tables(page_html: str) -> tuple[list[list[str]], list[list[str]]]:
    """Return (rows, hrefs) for every top-level <table> on the page.

    Each top-level table is a list of rows; each row is a list of cell
    text. The hrefs list mirrors the rows structure and gives the href
    of the first <a> in each cell, or "" if none.
    """
    parser = _TableParser()
    parser.feed(page_html)
    return parser.rows, parser.hrefs


def find_roster_table(
    page_html: str,
    *,
    header_keywords: Iterable[str] = ("inmate", "name", "charge"),
    min_data_rows: int = 1,
) -> tuple[list[str], list[list[str]], list[list[str]]] | None:
    """Find the first <table> whose header row contains a keyword from
    ``header_keywords``. Returns (headers, data_rows, data_hrefs) or None.

    The table must have at least ``min_data_rows`` non-header rows.
    """
    rows, hrefs = parse_html_tables(page_html)
    if not rows:
        return None

    keywords = tuple(k.lower() for k in header_keywords)
    # Heuristic: the parser flattens across top-level tables, so group
    # rows into chunks by detecting header rows that match keywords.
    chunks: list[tuple[list[str], list[list[str]], list[list[str]]]] = []
    current_header: list[str] | None = None
    current_rows: list[list[str]] = []
    current_hrefs: list[list[str]] = []
    for r, h in zip(rows, hrefs):
        joined = " ".join(c.lower() for c in r)
        if any(kw in joined for kw in keywords):
            # Start a new table chunk
            if current_header is not None and current_rows:
                chunks.append((current_header, current_rows, current_hrefs))
            current_header = r
            current_rows = []
            current_hrefs = []
        elif current_header is not None:
            current_rows.append(r)
            current_hrefs.append(h)
    if current_header is not None and current_rows:
        chunks.append((current_header, current_rows, current_hrefs))

    for header, data_rows, data_hrefs in chunks:
        if len(data_rows) < min_data_rows:
            continue
        return header, data_rows, data_hrefs
    return None


def index_by_header(
    headers: list[str],
    *candidates: str,
) -> int | None:
    """Find the column index whose header matches any candidate.

    Matching is case-insensitive and ignores non-alphanumeric chars, so
    "Booking Date", "booking-date", and "BOOKING_DATE" all match
    "booking date".
    """
    norm = [re.sub(r"[^a-z0-9]+", " ", h.lower()).strip() for h in headers]
    for cand in candidates:
        key = re.sub(r"[^a-z0-9]+", " ", cand.lower()).strip()
        for i, h in enumerate(norm):
            if key == h or key in h or h in key:
                return i
    return None


# ---------------------------------------------------------------------------
# Park County (HTML table) — concrete adapter
# ---------------------------------------------------------------------------


def _parse_park_rows(page_html: str) -> list[tuple[str, str, str]]:
    """Extract (name, charge/bond, holding agency/date) rows from the Park table.

    The page wraps the roster in nested tables, which confuses the shared
    ``_TableParser`` (it emits one cell per character). Match ``<tr>`` blocks
    directly instead.
    """
    import html as _html

    rows: list[tuple[str, str, str]] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page_html, re.S | re.I):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
        texts = [
            _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c))).strip()
            for c in cells
        ]
        if len(texts) != 3:
            continue
        name, charge, agency = texts
        if not name or "," not in name:
            continue
        if any(ch.isdigit() for ch in name):
            continue
        if name.lower() in {"inmate", "name"}:
            continue
        rows.append((name, charge, agency))
    return rows


def _records_from_park_rows(rows: list[tuple[str, str, str]], source_url: str) -> list[JailBookingRecord]:
    records: list[JailBookingRecord] = []
    seen: set[str] = set()
    for raw_name, charges, agency in rows:
        # Park uses "Lastname, Firstname"
        last, first = (p.strip() for p in raw_name.split(",", 1))
        person_name = f"{first} {last}".strip()
        if not person_name:
            continue

        summary = charges
        if agency:
            summary = f"{charges} Holding agency/arrest: {agency}".strip()
        source_record_id = hashlib.sha1(
            f"park:{person_name.lower()}:{summary[:80].lower()}".encode("utf-8")
        ).hexdigest()[:20]
        if source_record_id in seen:
            continue
        seen.add(source_record_id)

        records.append(
            JailBookingRecord(
                source_record_id=source_record_id,
                person_name=person_name.title(),
                age=None,
                booking_number=source_record_id[:12],
                booking_at=None,
                charges_summary=summary,
                source_url=source_url,
            )
        )

    logger.info("Park County roster: parsed %d record(s) from %s", len(records), source_url)
    return records


def _looks_like_challenge(html: str) -> bool:
    """True when the response is a bot challenge rather than a normal roster page."""
    low = (html or "").lower()
    markers = (
        "just a moment",
        "cf-chl",
        "challenge-platform",
        "/cdn-cgi/challenge",
        "turnstile",
        "verify you are human",
        "verify you are a human",
        "performing security verification",
        "attention required",
        "wsidchk",
        "failedChecks",
    )
    return any(marker in low for marker in markers)


def fetch_park_bookings(source_url: str) -> list[JailBookingRecord]:
    """Scrape the Park County inmate roster.

    URL: https://www.parkcounty.org/Government-Departments/Sheriff-s-Office/Inmates-Housed/

    The page is a WordPress-hosted CivicPlus table with 3 columns:
    ``INMATE`` | ``CHARGE/BOND`` | ``HOLDING AGENCY/ ARREST DATE``.
    Inmate name is "Lastname, Firstname". Charges and bond amount live
    in the same cell separated by dollar amounts.

    The site sits behind a Cloudflare challenge that ``requests`` cannot pass,
    so when the static fetch yields no rows *and the response is a challenge*,
    the roster is rendered in headless Chromium and parsed from its text layout
    (name, charge/bond lines, then ``AGENCY / MM-DD-YYYY``). A normal page
    without a roster table is not retried in a browser.
    """
    try:
        response = fetch_url(source_url)
        records = _records_from_park_rows(_parse_park_rows(response.text), source_url)
        if records:
            return records
        if not _looks_like_challenge(response.text or ""):
            logger.info("Park County roster: no inmate rows found at %s", source_url)
            return []
    except Exception as exc:  # noqa: BLE001 — fall through to the browser path
        logger.info("Park County static fetch failed (%s); trying rendered page", exc)

    try:
        text = _fetch_park_rendered_text(source_url)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Park County rendered fetch failed: %s", exc)
        return []

    records = _records_from_park_text(text, source_url)
    if records:
        return records

    logger.info("Park County roster: no inmate rows found at %s", source_url)
    return []


# Park's rendered roster is a CSS layout, not a table:
#
#   Borquez, Isaiah
#   Felony Probation Violation
#   $2,500 Bond (District Court)
#   Drug Patch Prior to Release
#   SO / 11-19-2026
#
# Each entry starts with "Last, First" and ends with an agency/arrest-date
# line. Anything before the first name is site chrome; a trailing block with no
# agency line is an incomplete render and is dropped rather than guessed at.
_PARK_AGENCY_DATE_RE = re.compile(r"^([A-Z][A-Z&./\- ]{1,40}?)\s*/\s*(\d{1,2}-\d{2}-\d{4})\s*$")
_PARK_NAME_RE = re.compile(
    r"^[A-Z][A-Za-z'\-]+,\s*[A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-.]+)*$"
)
_PARK_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124 Safari/537.36"
)
_PARK_CHROME = os.getenv("MB_PLAYWRIGHT_EXECUTABLE_PATH", "/snap/bin/chromium")


def _parse_park_text(text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip().strip("\t").strip()
        if not line:
            continue
        match = _PARK_AGENCY_DATE_RE.match(line)
        if match and current is not None:
            current["agency"] = match.group(1).strip()
            current["arrest_date"] = match.group(2)
            entries.append(current)
            current = None
            continue
        if current is None and _PARK_NAME_RE.match(line):
            current = {"name": line, "lines": []}
            continue
        if current is not None:
            current["lines"].append(line)
    return entries


def _records_from_park_text(text: str, source_url: str) -> list[JailBookingRecord]:
    records: list[JailBookingRecord] = []
    seen: set[str] = set()
    for entry in _parse_park_text(text):
        last, first = (p.strip() for p in entry["name"].split(",", 1))
        person_name = f"{first} {last}".strip()
        if not person_name:
            continue
        charges = "; ".join(entry["lines"]).strip()
        agency_line = entry.get("agency", "") or ""
        if entry.get("arrest_date"):
            agency_line = f"{agency_line} / {entry['arrest_date']}".strip(" /")
        summary = f"{charges} Holding agency/arrest: {agency_line}".strip()
        try:
            booking_at = datetime.strptime(entry["arrest_date"], "%m-%d-%Y").strftime("%Y-%m-%d 00:00:00")
        except ValueError:
            booking_at = None
        source_record_id = hashlib.sha1(
            f"park:{person_name.lower()}:{summary[:80].lower()}".encode("utf-8")
        ).hexdigest()[:20]
        if source_record_id in seen:
            continue
        seen.add(source_record_id)
        records.append(
            JailBookingRecord(
                source_record_id=source_record_id,
                person_name=person_name.title(),
                age=None,
                booking_number=source_record_id[:12],
                booking_at=booking_at,
                charges_summary=summary,
                source_url=source_url,
            )
        )
    logger.info("Park County roster: parsed %d record(s) from rendered page", len(records))
    return records


def _fetch_park_rendered_text(source_url: str, attempts: int = 2) -> str:
    """Render the Park roster in headless Chromium, retrying Cloudflare challenges."""
    from playwright.sync_api import sync_playwright

    last_error: Exception | None = None
    for attempt in range(attempts):
        pw = None
        try:
            pw = sync_playwright().start()
            launch_kwargs: dict = {"headless": True, "args": ["--no-sandbox", "--disable-gpu"]}
            if os.path.exists(_PARK_CHROME):
                launch_kwargs["executable_path"] = _PARK_CHROME
            browser = pw.chromium.launch(**launch_kwargs)
            try:
                page = browser.new_page(user_agent=_PARK_UA)
                page.goto(source_url, wait_until="domcontentloaded", timeout=45000)
                text = ""
                for _ in range(12):
                    time.sleep(2)
                    text = page.inner_text("body")
                    lowered = text.lower()
                    if "inmate roster" in lowered and "list of inmates" in lowered:
                        return text
                    if "verification" not in lowered and len(text) > 2000:
                        return text
                last_error = RuntimeError("roster did not render (Cloudflare challenge?)")
                raise last_error
            finally:
                browser.close()
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        finally:
            if pw is not None:
                pw.stop()
        time.sleep(4 * (attempt + 1))
    raise RuntimeError(f"Park County rendered fetch failed after {attempts} attempts: {last_error}")


# ---------------------------------------------------------------------------
# Beaverhead (PDF) — concrete adapter
# ---------------------------------------------------------------------------


# Each inmate block in the Beaverhead PDF starts with:
#   Book#: 26BK00095 Name: AMOS,NICHOLASC NameID: 21693 Rel.Dt: **/**/**
_BEAVERHEAD_INMATE_HEADER = re.compile(
    r"Book#\s*:\s*(?P<book>\S+)\s+"
    r"Name\s*:\s*(?P<name>[A-Z][A-Z\-' ]*,\s*[A-Z][A-Z\-' ]*?)"
    r"(?=\s+NameID|\s+Book#|\s+Statute#|\s+Inmate|$)",
    re.IGNORECASE,
)


def fetch_beaverhead_bookings(source_url: str) -> list[JailBookingRecord]:
    """Scrape the Beaverhead County inmate roster PDF.

    URL pattern: https://beaverheadcountymt.gov/wp-content/uploads/YYYY/MM/Jail-Roster.pdf

    The PDF is text-extractable (not scanned). Each inmate is a
    "Book#: <id> Name: <LAST,FIRST>" header followed by a list of
    charges / statute rows. Booking date is the "Date" column in the
    statute rows; we capture the earliest as ``booking_at``.
    """
    response = fetch_url(source_url)
    if not response.content[:5].startswith(b"%PDF-"):
        raise ValueError(
            f"Beaverhead roster URL did not return a PDF (got {response.headers.get('Content-Type','')[:40]})"
        )
    try:
        import pdfplumber
    except ImportError as exc:
        raise RuntimeError("pdfplumber is required for the Beaverhead PDF adapter") from exc

    # pdfplumber needs a seekable file; response.raw is a stream that
    # doesn't support seek(). Read into a BytesIO and pass that.
    import io
    pdf_bytes = response.content
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        text = "\n".join((page.extract_text() or "") for page in pdf.pages)

    if not text.strip():
        logger.info("Beaverhead roster: PDF contained no extractable text")
        return []

    return _parse_beaverhead_text(text, source_url=source_url)


def _parse_beaverhead_text(text: str, *, source_url: str) -> list[JailBookingRecord]:
    """Parse the extracted text of the Beaverhead PDF.

    Splits the text on the ``Book#:`` headers, then takes the first
    "Date" column value in each inmate's chunk as the booking date.
    """
    # Normalize whitespace
    text = re.sub(r"\s+", " ", text)

    records: list[JailBookingRecord] = []
    seen: set[str] = set()

    # Use the regex to find each inmate block; spans are based on the
    # matches and the gap between them.
    matches = list(_BEAVERHEAD_INMATE_HEADER.finditer(text))
    for i, m in enumerate(matches):
        book = m.group("book").strip()
        raw_name = m.group("name").strip()
        # Normalize the name: "AMOS,NICHOLASC" -> "Nicholas C. Amos"
        person_name = _normalize_beaverhead_name(raw_name)
        if not person_name:
            continue

        chunk_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunk = text[m.end():chunk_end]

        # First date in the chunk, in MM/DD/YY format
        date_m = re.search(r"\b(\d{1,2}/\d{1,2}/\d{2,4})\b", chunk)
        booking_at = _normalize_beaverhead_date(date_m.group(1)) if date_m else None

        # Charges: statute descriptions between "Statute" and the next
        # statute line. Easier: keep first ~200 chars of the chunk as
        # the charges summary.
        charges_summary = chunk.strip()[:240].rstrip()
        if not charges_summary:
            charges_summary = "Beaverhead County inmate — see official roster for charges."

        source_record_id = hashlib.sha1(
            f"beaverhead:{book}:{person_name.lower()}".encode("utf-8")
        ).hexdigest()[:20]
        if source_record_id in seen:
            continue
        seen.add(source_record_id)

        records.append(
            JailBookingRecord(
                source_record_id=source_record_id,
                person_name=person_name,
                age=None,
                booking_number=book,
                booking_at=booking_at,
                charges_summary=charges_summary,
                source_url=source_url,
            )
        )

    logger.info("Beaverhead roster: parsed %d record(s) from %s", len(records), source_url)
    return records


def _normalize_beaverhead_name(raw: str) -> str:
    """Convert ``AMOS,NICHOLASC`` -> ``Nicholas C. Amos``.

    The PDF is space-stripped so the first name runs into the middle
    initial without a space. We try to detect that pattern: if the
    part after the comma is a single long all-caps word, we look for
    a likely split between first name and middle initial.
    """
    raw = re.sub(r"\s+", " ", raw).strip().rstrip(",")
    if "," not in raw:
        return raw.title()
    last, first = (p.strip() for p in raw.split(",", 1))
    if not first:
        return last.title()
    # Heuristic: "NICHOLASC" -> "NICHOLAS C" (trailing single uppercase letter)
    # Only triggers when the first name is long enough that the trailing
    # letter is plausibly a middle initial (>= 5 chars before it).
    m = re.match(r"^([A-Z][A-Z\-']{3,})([A-Z])$", first)
    if m:
        first = f"{m.group(1)} {m.group(2)}."
    return f"{first.title()} {last.title()}"


def _normalize_beaverhead_date(raw: str) -> str | None:
    """Convert ``03/09/26`` -> ``2026-03-09`` (ISO)."""
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", raw)
    if not m:
        return None
    mm, dd, yy = m.groups()
    if len(yy) == 2:
        yy = f"20{yy}" if int(yy) < 80 else f"19{yy}"
    return f"{yy}-{int(mm):02d}-{int(dd):02d}"


# ---------------------------------------------------------------------------
# Chouteau County (PDF, link discovered from Wix landing page) — concrete adapter
# ---------------------------------------------------------------------------


class RosterLinkUnavailable(RuntimeError):
    """Raised when a roster landing page no longer exposes the expected
    download link (site layout changed, or the page is temporarily
    unavailable). Callers treat this as a non-fatal skip so they don't
    mistake it for "every inmate was released"."""


# Each row starts with "MM/DD/YY HH:MM Last, First Age Hold Reasons".
# Long names/charges wrap across lines in the extracted text, so we
# accumulate every line after a record start until the next one.
_CHOUTEAU_RECORD_START = re.compile(
    r"^(\d{1,2}/\d{1,2}/\d{2,4})\s+(\d{1,2}:\d{2})\s+(.*)$"
)
_CHOUTEAU_PDF_LINK = re.compile(r'(?:href="([^"]*Inmate_Population[^"]*\.pdf[^"]*)")')
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})


def fetch_chouteau_bookings(source_url: str) -> list[JailBookingRecord]:
    """Scrape the Chouteau County inmate roster.

    The Chouteau County Sheriff site (Wix-hosted) publishes the roster as a
    dated PDF whose URL contains a volatile UUID + ``?ver=`` timestamp and
    changes on every publish. So we fetch the landing page, discover the
    current ``Inmate_Population_*.pdf`` link, download that PDF, and parse
    its text. The ``source_url`` passed in is the landing page
    (https://chouteaucountysheriff.com/); the PDF URL is derived from it.
    """
    landing = fetch_url(source_url)
    match = _CHOUTEAU_PDF_LINK.search(landing.text)
    if not match:
        raise RosterLinkUnavailable(
            "Chouteau landing page did not contain an Inmate_Population PDF link; "
            "site layout may have changed."
        )
    href = match.group(1)
    if href.startswith("//"):
        pdf_url = "https:" + href
    elif href.startswith("http"):
        pdf_url = href
    else:
        pdf_url = urljoin(source_url, href)

    pdf_resp = fetch_url(pdf_url)
    if not pdf_resp.content[:5].startswith(b"%PDF-"):
        raise RosterLinkUnavailable(
            f"Chouteau roster URL did not return a PDF (got "
            f"{pdf_resp.headers.get('Content-Type', '')[:40]})"
        )
    try:
        import io
        import pdfplumber
    except ImportError as exc:
        raise RuntimeError("pdfplumber is required for the Chouteau PDF adapter") from exc

    with pdfplumber.open(io.BytesIO(pdf_resp.content)) as pdf:
        text = "\n".join((page.extract_text() or "") for page in pdf.pages)

    if not text.strip():
        raise RosterLinkUnavailable("Chouteau roster PDF contained no extractable text")

    return _parse_chouteau_text(text, source_url=pdf_url)


def _parse_chouteau_text(text: str, *, source_url: str) -> list[JailBookingRecord]:
    """Parse extracted Chouteau PDF text into records.

    Lines that begin with a ``MM/DD/YY HH:MM`` stamp start a new inmate;
    everything until the next stamp (including wrapped lines) belongs to
    that inmate. The first name sometimes wraps onto its own trailing line
    (e.g. ``Spotted Eagle, 52 ... Concurrent`` then ``Stephanie``), which is
    recovered by taking the age as the first bare integer and, when no token
    precedes it, treating the final token of the block as the first name.
    """
    lines = [ln.strip() for ln in text.splitlines()]
    records: list[JailBookingRecord] = []
    seen: set[str] = set()

    current: tuple[re.Match, list[str]] | None = None
    for ln in lines:
        m = _CHOUTEAU_RECORD_START.match(ln)
        if m:
            if current is not None:
                _chouteau_flush(current, source_url, seen, records)
            current = (m, [m.group(3)])
        elif current is not None and ln:
            current[1].append(ln)
    if current is not None:
        _chouteau_flush(current, source_url, seen, records)

    logger.info("Chouteau roster: parsed %d record(s) from %s", len(records), source_url)
    return records


def _chouteau_flush(
    current: tuple[re.Match, list[str]],
    source_url: str,
    seen: set[str],
    out: list[JailBookingRecord],
) -> None:
    match, body_parts = current
    body = " ".join(p for p in body_parts if p).strip()
    if "," not in body:
        return
    surname, rest = body.split(",", 1)
    surname = surname.strip()
    rest = rest.strip()
    if not surname:
        return

    tokens = rest.split()
    age: int | None = None
    age_idx: int | None = None
    for i, tok in enumerate(tokens):
        if re.fullmatch(r"\d{1,3}", tok):
            age = int(tok)
            age_idx = i
            break

    if age_idx is None:
        first = ""
        reasons = rest
    else:
        preceding = tokens[:age_idx]
        following = tokens[age_idx + 1:]
        if preceding:
            # Move a trailing generational suffix (Jr/Sr/II/III/IV) to the
            # surname so the display reads "First Last Suffix", e.g.
            # "Bullshoe, Galen Jr" -> "Galen Bullshoe Jr".
            suffix = ""
            if preceding and preceding[-1].lower() in _NAME_SUFFIXES:
                suffix = " " + preceding.pop()
            first = " ".join(preceding)
            if suffix:
                surname = f"{surname}{suffix}"
            reasons = " ".join(following)
        elif following:
            # Orphaned first name wrapped to the end of the block.
            first = following[-1]
            reasons = " ".join(following[:-1])
        else:
            first = ""
            reasons = ""

    person_name = f"{first} {surname}".strip() if first else surname
    if not person_name:
        return

    booking_at = _normalize_chouteau_date(match.group(1))
    booking_time = match.group(2)
    charges = reasons.strip()
    if not charges:
        charges = "Chouteau County inmate — see official roster for hold reasons."

    source_record_id = hashlib.sha1(
        f"chouteau:{person_name.lower()}:{booking_at}:{booking_time}".encode("utf-8")
    ).hexdigest()[:20]
    if source_record_id in seen:
        return
    seen.add(source_record_id)

    out.append(
        JailBookingRecord(
            source_record_id=source_record_id,
            person_name=person_name.title(),
            age=age,
            booking_number=source_record_id[:12],
            booking_at=booking_at,
            charges_summary=charges[:1000],
            source_url=source_url,
        )
    )


def _normalize_chouteau_date(raw: str) -> str | None:
    """Convert ``06/27/26`` -> ``2026-06-27`` (ISO), or None if unparseable."""
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", raw)
    if not m:
        return None
    mm, dd, yy = m.groups()
    if len(yy) == 2:
        yy = f"20{yy}" if int(yy) < 80 else f"19{yy}"
    return f"{yy}-{int(mm):02d}-{int(dd):02d}"


# ---------------------------------------------------------------------------
# Common fetch helper
# ---------------------------------------------------------------------------


def fetch_url(
    source_url: str,
    *,
    timeout: int = 45,
    headers: dict[str, str] | None = None,
) -> requests.Response:
    """GET a URL with the project's standard headers.

    Raises ``requests.HTTPError`` on non-2xx so the caller can fall back
    or surface a clear error. Retries are the caller's responsibility.
    """
    session_headers = {
        "User-Agent": "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        session_headers.update(headers)
    response = requests.get(source_url, headers=session_headers, timeout=timeout, allow_redirects=True)
    response.raise_for_status()
    return response


__all__ = [
    "parse_html_tables",
    "find_roster_table",
    "index_by_header",
    "fetch_url",
    "fetch_park_bookings",
    "fetch_beaverhead_bookings",
    "fetch_chouteau_bookings",
    "RosterLinkUnavailable",
]

