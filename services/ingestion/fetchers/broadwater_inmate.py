"""
broadwater_inmate.py
====================
Fetches the Broadwater County (MT) jail roster from the sheriff's HTML page.

Roster URL: https://www.broadwatercountysheriff.org/roster.php
Layout: one card per inmate (``div.inmate_div``) with a name, booking number,
booking date, charges and bond.  The page is paginated 10 inmates per page
via ``roster.php?grp=N`` (page 1 is the bare roster), and the cards are
followed in booking-date-descending order.

The ingest box has a TCP-level route block to the site's edge (direct
connections to 34.94.199.155:443 time out), so direct HTTP is attempted
first and the Jina Reader HTML endpoint is used as a fallback when the
direct connection fails.  The fallback is logged so the source's transport
is visible in the run notes.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import logging
import re
import time
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import requests

from services.ingestion.models import JailBookingRecord

logger = logging.getLogger(__name__)

ROSTER_URL = "https://www.broadwatercountysheriff.org/roster.php"
JINA_READER = "https://r.jina.ai"
USER_AGENT = "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com)"
DIRECT_TIMEOUT = 10
FALLBACK_TIMEOUT = 60
MAX_PAGES = 20

# Once direct HTTP fails for this page, don't repeat the slow TCP connect for
# every pagination link in the same run -- fall straight to the Jina Reader.
_direct_disabled = False

_NAME_RE = re.compile(r"^[A-Z][A-Z' .-]*,\s*[A-Z][A-Z' .-]*$")
_BOOKING_FORMATS = (
    "%m-%d-%Y - %I:%M:%S %p",
    "%m-%d-%Y - %I:%M %p",
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%y %I:%M:%S %p",
    "%m/%d/%y %I:%M %p",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%m/%d/%Y",
    "%Y-%m-%d",
)


class _TextExtractor(HTMLParser):
    """Convert the roster HTML into newline-friendly plain text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._skip_depth += 1
        elif tag in {"br", "hr"}:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif tag in {
            "p", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4",
            "h5", "h6",
        }:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def text(self) -> str:
        text = html_lib.unescape("".join(self._parts))
        text = text.replace("\xa0", " ")
        text = re.sub(r"\r", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text


def _text_lines(html: str) -> list[str]:
    parser = _TextExtractor()
    parser.feed(html)
    lines = [re.sub(r"\s+", " ", line).strip() for line in parser.text().splitlines()]
    return [line for line in lines if line]


def _looks_like_roster(html: str) -> bool:
    return (
        "Booking #:" in html
        and "Booking Date:" in html
        and "Charges:" in html
    )


def _display_name(raw: str) -> str:
    """Format ``LAST, FIRST`` as ``Last, First`` (keeps the source order)."""
    raw = " ".join(raw.split())
    if "," not in raw:
        return raw.title()
    last, first = raw.split(",", 1)

    def _part(value: str) -> str:
        value = value.strip()
        if not value:
            return value
        pieces = []
        for token in value.split():
            if token.upper() in {"II", "III", "IV"}:
                pieces.append(token.upper())
            else:
                pieces.append(token.title())
        return " ".join(pieces)

    return f"{_part(last)}, {_part(first)}"


def _parse_booking_datetime(value: str) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    raw = re.sub(r"\b(am|pm)\b", lambda match: match.group(1).upper(), raw, flags=re.IGNORECASE)
    for fmt in _BOOKING_FORMATS:
        try:
            from datetime import datetime

            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


def _parse_roster_page(html: str, page_url: str) -> list[JailBookingRecord]:
    lines = _text_lines(html)
    records: list[JailBookingRecord] = []
    idx = 0

    while idx < len(lines):
        line = lines[idx]
        if not _NAME_RE.match(line):
            idx += 1
            continue
        # Card layout: name, "Booking #:", number, "Booking Date:", date,
        # "Charges:", charge lines, "Bond:", bond value.
        if idx + 5 >= len(lines):
            break
        if (
            lines[idx + 1] != "Booking #:"
            or lines[idx + 3] != "Booking Date:"
            or lines[idx + 5] != "Charges:"
        ):
            idx += 1
            continue

        booking_number = lines[idx + 2].strip()
        booking_at = _parse_booking_datetime(lines[idx + 4])

        scan_idx = idx + 6
        charge_lines: list[str] = []
        while scan_idx < len(lines) and lines[scan_idx] != "Bond:":
            candidate = lines[scan_idx]
            if candidate not in {"View Profile >>>", "* * *"}:
                charge_lines.append(candidate)
            scan_idx += 1
        if scan_idx >= len(lines):
            idx += 1
            continue

        bond_value = lines[scan_idx + 1].strip() if scan_idx + 1 < len(lines) else ""
        charges_summary = (
            "; ".join(charge_lines)
            if charge_lines
            else "Charge details available on the official Broadwater County roster."
        )
        if bond_value:
            bond_text = (
                bond_value
                if bond_value == "Bond amount unavailable"
                else f"Bond {bond_value}"
            )
            charges_summary = f"{charges_summary}; {bond_text}"

        record_key = booking_number or hashlib.sha1(
            f"{line}|{booking_at or ''}|{page_url}".encode()
        ).hexdigest()[:20]
        records.append(
            JailBookingRecord(
                source_record_id=f"broadwater:{record_key}",
                person_name=_display_name(line),
                age=None,
                booking_number=booking_number,
                booking_at=booking_at,
                charges_summary=charges_summary,
                source_url=page_url,
            )
        )
        idx = scan_idx + 2

    return records


def _page_urls(html: str, base_url: str) -> list[str]:
    """Collect the current-inmate pages (base plus ``grp=N`` pages)."""
    found = {base_url}
    for href in re.findall(r'href=["\']([^"\']*roster\.php[^"\']*)["\']', html, re.IGNORECASE):
        absolute = urljoin(base_url, html_lib.unescape(href))
        parsed = urlparse(absolute)
        if parsed.path.rstrip("/") != "/roster.php":
            continue
        query = parse_qs(parsed.query, keep_blank_values=True)
        if "released" in query:
            continue
        group = query.get("grp", [""])[0]
        if group and not group.isdigit():
            continue
        clean_query = {key: value for key, value in query.items() if key == "grp"}
        found.add(urlunparse(parsed._replace(query=urlencode(clean_query, doseq=True))))

    def sort_key(page_url: str) -> tuple[int, str]:
        query = parse_qs(urlparse(page_url).query)
        group = query.get("grp", ["0"])[0]
        return (int(group) if group.isdigit() else 0, page_url)

    return sorted(found, key=sort_key)[:MAX_PAGES]


def _direct_html(url: str) -> str:
    response = requests.get(
        url,
        timeout=DIRECT_TIMEOUT,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    response.raise_for_status()
    return response.text


def _jina_html(url: str) -> str:
    response = requests.get(
        f"{JINA_READER}/{url}",
        timeout=FALLBACK_TIMEOUT,
        headers={
            "User-Agent": USER_AGENT,
            "X-Return-Format": "html",
            "X-No-Cache": "true",
        },
    )
    response.raise_for_status()
    return response.text


def _fetch_via_jina(url: str) -> tuple[str, str]:
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            html = _jina_html(url)
            if _looks_like_roster(html):
                logger.warning(
                    "Broadwater roster for %s fetched via Jina Reader (direct blocked)",
                    url,
                )
                return html, "jina"
            last_error = RuntimeError("Jina Reader returned an unexpected page")
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        if attempt == 0:
            time.sleep(2)
    raise RuntimeError(
        f"Broadwater roster fetch failed for {url} (direct and Jina fallback): {last_error}"
    )


def _fetch_page(url: str) -> tuple[str, str]:
    """Return (html, transport).  Direct first; Jina Reader on any failure."""
    global _direct_disabled
    if not _direct_disabled:
        try:
            html = _direct_html(url)
            if _looks_like_roster(html):
                return html, "direct"
            logger.warning("Broadwater direct fetch returned an unexpected page for %s", url)
        except Exception as exc:  # noqa: BLE001 - fallback is the point
            logger.warning("Broadwater direct fetch failed for %s: %s", url, exc)
        # The ingest box cannot route to the site; don't burn the full timeout
        # on every pagination link in this run.
        _direct_disabled = True
    return _fetch_via_jina(url)


def fetch_broadwater_bookings(source_url: str) -> list[JailBookingRecord]:
    """Fetch every current-inmate page from the Broadwater County roster."""
    base_url = (source_url or ROSTER_URL).strip()
    parsed = urlparse(base_url)
    # Older source rows point at the /inmate_roster chooser, which lists no
    # inmates; normalize it to the actual roster page.
    if parsed.path.rstrip("/") == "/inmate_roster":
        base_url = ROSTER_URL
    elif parsed.path.rstrip("/") == "/roster.php":
        query = parse_qs(parsed.query, keep_blank_values=True)
        if "released" in query:
            query.pop("released")
            base_url = urlunparse(parsed._replace(query=urlencode(query, doseq=True)))

    first_html, _ = _fetch_page(base_url)
    page_urls = _page_urls(first_html, base_url)

    records: list[JailBookingRecord] = []
    seen_ids: set[str] = set()
    transports: set[str] = set()
    for page_url in page_urls:
        html, transport = _fetch_page(page_url)
        transports.add(transport)
        for record in _parse_roster_page(html, page_url):
            if record.source_record_id in seen_ids:
                continue
            seen_ids.add(record.source_record_id)
            records.append(record)

    logger.info(
        "Broadwater roster: %d record(s) from %d page(s) via %s",
        len(records),
        len(page_urls),
        "/".join(sorted(transports)) or "unknown",
    )
    return records


__all__ = ["fetch_broadwater_bookings"]