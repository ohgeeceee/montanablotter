#!/usr/bin/env python3
"""
yellowstone_inmate.py
=====================
Fetches Yellowstone County jail roster and inmate charge details from their
sheriff website.  Integrates into the standard Montana Blotter ingestion
pipeline.
"""

from __future__ import annotations

import html
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Iterable
from urllib.parse import unquote, urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

# Real-browser UA: the county's WAF 403s non-browser clients.
_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

SHERIFF_URL = "https://www.yellowstonecountymt.gov/sheriff/"
DEFAULT_ROSTER_URL = "https://www.yellowstonecountymt.gov/Sheriff/Detention/dcsearch.asp"
YELLOWSTONE_CHARGE_LOOKBACK_DAYS = 7
YELLOWSTONE_MAX_WORKERS = max(1, int(os.getenv("MB_YELLOWSTONE_MAX_WORKERS", "4")))

_WORDS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}


@dataclass
class YellowstoneRecord:
    source_record_id: str
    person_name: str
    booking_number: str
    booking_at: str | None
    charges_summary: str
    source_url: str | None = None


def _parse_value(raw: str) -> int:
    token = raw.strip()
    if token.isdigit():
        return int(token)
    lowered = token.lower()
    if lowered not in _WORDS:
        raise RuntimeError(f"Unsupported Yellowstone prompt token: {token}")
    return _WORDS[lowered]


def _solve_prompt(page_html: str) -> str:
    match = re.search(r'<label for="Answer"[^>]*>([^<]+)</label>', page_html)
    if not match:
        raise RuntimeError("Yellowstone verification prompt not found")
    label = _text_from_html(match.group(1))
    expr = label.split("=")[0].strip()
    parts = expr.split()
    if len(parts) != 3:
        raise RuntimeError(f"Unexpected Yellowstone prompt: {label}")
    left = _parse_value(parts[0])
    op = parts[1]
    right = _parse_value(parts[2])
    if op == "+":
        return str(left + right)
    if op == "-":
        return str(left - right)
    raise RuntimeError(f"Unsupported Yellowstone operator: {op}")


def _text_from_html(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


class _BrowserRequired(Exception):
    """Raised when the page needs a real browser (JS-injected token/WAF)."""


def _fetch_via_browser(roster_url: str) -> list[YellowstoneRecord]:
    """Fallback: drive headless Chromium through the roster search.

    The county injects the ASP.NET ``csrfToken`` via JavaScript and its WAF
    rejects plain HTTP clients, so the verification prompt must be solved in a
    real browser context.
    """
    from playwright.sync_api import sync_playwright

    chrome = os.getenv("MB_PLAYWRIGHT_EXECUTABLE_PATH") or "/usr/bin/google-chrome"
    if not os.path.exists(chrome):
        for candidate in ("/usr/bin/google-chrome", "/snap/bin/chromium"):
            if os.path.exists(candidate):
                chrome = candidate
                break
    launch_kwargs: dict = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
    if chrome and os.path.exists(chrome):
        launch_kwargs["executable_path"] = chrome

    user_agent = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(**launch_kwargs)
        try:
            page = browser.new_page(user_agent=user_agent)
            page.goto(roster_url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(2_000)

            answer_input = page.query_selector('input[name="Answer"]')
            if not answer_input:
                logger.warning("Yellowstone browser fallback: no Answer field")
                return []

            # The prompt is re-rendered per request; read the live label.
            label = ""
            try:
                label = page.eval_on_selector(
                    'label[for="Answer"]', "el => el.textContent"
                ) or ""
            except Exception:
                pass
            expr = label.split("=")[0].strip()
            parts = expr.split()
            answer = ""
            if len(parts) == 3:
                try:
                    left = _parse_value(parts[0])
                    right = _parse_value(parts[2])
                    answer = str(left + right if parts[1] == "+" else left - right)
                except Exception:
                    answer = ""
            if not answer:
                logger.warning("Yellowstone browser fallback: could not solve %r", label)
                return []

            answer_input.fill(answer)
            try:
                full = page.query_selector('input[name="ViewFullRoster"]')
                if full and not full.is_checked():
                    full.check()
            except Exception:
                pass
            page.click('button[type="submit"][value="Search"], input[value="Search"]', timeout=90_000)
            page.wait_for_timeout(6_000)

            body_text = page.inner_text("body")
            html_source = page.content()
            rows = _parse_full_roster(html_source)
            if not rows and ("You must enter either" in body_text or "Please solve the math" in body_text):
                logger.warning("Yellowstone browser fallback: verification rejected")
                return []
            return [
                YellowstoneRecord(
                    source_record_id=(
                        f"yellowstone:{(r.get('jacket_number') or '').strip()}:"
                        + str(_normalize_datetime(f"{r.get('booking_date') or ''} 12:00 AM") or '')
                    ),
                    person_name=", ".join(
                        part for part in [
                            (r.get("last_name") or "").strip().title(),
                            " ".join(
                                p.title() for p in [
                                    (r.get("first_name") or "").strip(),
                                    (r.get("middle_name") or "").strip(),
                                ] if p
                            ),
                        ] if part
                    ),
                    booking_number=str(r.get("jacket_number") or "").strip(),
                    booking_at=_normalize_datetime(
                        f"{r.get('booking_date') or ''} 12:00 AM"
                    ),
                    charges_summary=(
                        "Charge details available on the official Yellowstone County inmate page."
                    ),
                    source_url=roster_url,
                )
                for r in rows
                if (r.get("jacket_number") or "").strip()
            ]
        finally:
            browser.close()



def _parse_roster_csv(csv_text: str, source_url: str) -> list[YellowstoneRecord]:
    """Parse the county's published JailRoster CSV (the reliable primary source).

    Columns: Last Name, First Name, Middle Name, Jacket Number, Housing Unit,
    Total Bond, Booking Date, Date of Birth.
    """
    import csv
    import io

    records: list[YellowstoneRecord] = []
    seen: set[str] = set()
    try:
        reader = csv.DictReader(io.StringIO(csv_text))
        for row in reader:
            last = (row.get("Last Name") or "").strip().title()
            first = (row.get("First Name") or "").strip().title()
            middle = (row.get("Middle Name") or "").strip().title()
            jacket = (row.get("Jacket Number") or "").strip()
            if not last and not jacket:
                continue
            person_name = ", ".join(
                part for part in [last, " ".join(p for p in [first, middle] if p)] if part
            )
            booking_at = _normalize_datetime(f"{row.get('Booking Date') or ''} 12:00 AM")
            sid = f"yellowstone:{jacket}:{booking_at or ''}"
            if sid in seen:
                continue
            seen.add(sid)
            records.append(
                YellowstoneRecord(
                    source_record_id=sid,
                    person_name=person_name,
                    booking_number=jacket,
                    booking_at=booking_at,
                    charges_summary=(
                        "Charge details available on the official Yellowstone County inmate page."
                    ),
                    source_url=source_url,
                )
            )
    except Exception as exc:  # pragma: no cover
        logger.warning("Yellowstone CSV parse failed: %s", exc)
        return []
    logger.info("Parsed %d Yellowstone records from CSV", len(records))
    return records


def _fetch_yellowstone_roster_csv(source_url: str) -> list[YellowstoneRecord]:
    """Fetch the county-published roster CSV. Returns [] when unavailable."""
    match = re.split(r"/sheriff/", source_url, maxsplit=1, flags=re.IGNORECASE)
    base = match[0].rstrip("/") if match else (source_url or "").rstrip("/")
    candidates = [
        f"{base}/sheriff/detention/JailRoster/JailRoster.csv",
        f"{base}/Sheriff/Detention/JailRoster/JailRoster.csv",
    ]
    session = requests.Session()
    session.headers.update({"User-Agent": _BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
    for url in candidates:
        try:
            resp = session.get(url, timeout=45)
            if resp.status_code != 200:
                continue
            text = resp.text
            if "Last Name" not in text or "Jacket Number" not in text:
                continue
            records = _parse_roster_csv(text, url)
            if records:
                return records
        except Exception as exc:
            logger.info("Yellowstone CSV fetch failed for %s: %s", url, exc)
            continue
    return []


def _normalize_datetime(value: str) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    raw = re.sub(r"\b(am|pm)\b", lambda match: match.group(1).upper(), raw, flags=re.IGNORECASE)
    candidates = (
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%y %I:%M:%S %p",
        "%m/%d/%y %I:%M %p",
        "%m-%d-%Y - %I:%M:%S %p",
        "%m-%d-%Y - %I:%M %p",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%m/%d/%Y",
        "%Y-%m-%d",
    )
    for fmt in candidates:
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


def _should_fetch_yellowstone_charge_detail(booking_at: str | None) -> bool:
    if not booking_at:
        return True
    try:
        booked_at = datetime.strptime(booking_at, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return True
    cutoff = datetime.now().replace(microsecond=0) - timedelta(days=YELLOWSTONE_CHARGE_LOOKBACK_DAYS)
    return booked_at >= cutoff


def _parse_full_roster(page_html: str) -> list[dict[str, str | None]]:
    """Parse the full-roster table (no detail links, 8 columns)."""
    table_match = re.search(
        r'<table class="table table-striped _table-sm caption-top data-table">(.*?)</table>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not table_match:
        return []
    rows: list[dict[str, str | None]] = []
    for row_html in re.findall(r"<tr>(.*?)</tr>", table_match.group(1), re.IGNORECASE | re.DOTALL):
        cell_matches = re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.IGNORECASE | re.DOTALL)
        if len(cell_matches) != 8:
            continue
        rows.append(
            {
                "last_name": _text_from_html(cell_matches[0]),
                "first_name": _text_from_html(cell_matches[1]),
                "middle_name": _text_from_html(cell_matches[2]),
                "jacket_number": _text_from_html(cell_matches[3]),
                "housing_unit": _text_from_html(cell_matches[4]),
                "total_bond": _text_from_html(cell_matches[5]),
                "booking_date": _text_from_html(cell_matches[6]),
                "date_of_birth": _text_from_html(cell_matches[7]),
            }
        )
    return rows


def _parse_search_result(page_html: str, base_url: str) -> list[dict[str, str | None]]:
    """Parse a name-search result table (has detail links, 7 columns)."""
    table_match = re.search(
        r'<table class="table table-striped table-sm caption-top data-table">(.*?)</table>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not table_match:
        return []
    rows: list[dict[str, str | None]] = []
    for row_html in re.findall(r"<tr>(.*?)</tr>", table_match.group(1), re.IGNORECASE | re.DOTALL):
        cell_matches = re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.IGNORECASE | re.DOTALL)
        if len(cell_matches) != 7:
            continue
        detail_match = re.search(
            r'href="([^"]*inmatedet\.asp\?[^"]+)"',
            cell_matches[0],
            re.IGNORECASE,
        )
        rows.append(
            {
                "person_name": _text_from_html(cell_matches[0]),
                "jacket_number": _text_from_html(cell_matches[1]),
                "housing_unit": _text_from_html(cell_matches[2]),
                "detail_url": urljoin(base_url + "/", detail_match.group(1))
                if detail_match
                else None,
                "total_bond": _text_from_html(cell_matches[4]),
                "booking_date": _text_from_html(cell_matches[5]),
                "date_of_birth": _text_from_html(cell_matches[6]),
            }
        )
    return rows


def _parse_charges(page_html: str) -> str:
    table_match = re.search(
        r'<table class="table table-striped text-center data-table">(.*?)</table>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not table_match:
        return "Charge details available on the official Yellowstone County inmate page."
    summaries: list[str] = []
    for row_html in re.findall(r"<tr>(.*?)</tr>", table_match.group(1), re.IGNORECASE | re.DOTALL):
        cell_matches = re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.IGNORECASE | re.DOTALL)
        if len(cell_matches) != 5:
            continue
        charge_type = _text_from_html(cell_matches[2])
        charge = _text_from_html(cell_matches[3])
        bond_amount = _text_from_html(cell_matches[4])
        parts = [charge]
        if charge_type:
            parts.append(charge_type)
        if bond_amount:
            parts.append(f"Bond {bond_amount}")
        summaries.append(" | ".join([part for part in parts if part]))
    if not summaries:
        return "Charge details available on the official Yellowstone County inmate page."
    return "; ".join(summaries[:3])


def discover_roster_url(sheriff_url: str = SHERIFF_URL) -> str | None:
    """Discover the detention roster URL from the sheriff homepage."""
    resp = requests.get(
        sheriff_url,
        timeout=30,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    resp.raise_for_status()
    for match in re.findall(
        r'href="([^"]*(?:detention|jail|roster|inmate)[^"]*)"',
        resp.text,
        re.IGNORECASE,
    ):
        href = match.strip()
        if "dcsearch.asp" in href.lower():
            return urljoin(sheriff_url, href)
    return None


def _yellowstone_record_from_row(row: dict, roster_url: str) -> YellowstoneRecord:
    last_name = (row.get("last_name") or "").strip()
    first_name = (row.get("first_name") or "").strip()
    middle_name = (row.get("middle_name") or "").strip()
    person_name = ", ".join(
        [
            last_name.title(),
            " ".join(
                part.title() for part in [first_name, middle_name] if part
            ),
        ]
    )
    booking_number = (row.get("jacket_number") or "").strip()
    booking_at = _normalize_datetime(f"{row.get('booking_date') or ''} 12:00 AM")
    return YellowstoneRecord(
        source_record_id=(
            f"yellowstone:{booking_number}:{booking_at or ''}"
            if booking_number
            else f"yellowstone:{person_name.lower().replace(' ', '-')}"
        ),
        person_name=person_name.strip(),
        booking_number=booking_number,
        booking_at=booking_at,
        charges_summary=(
            "Charge details available on the official Yellowstone County inmate page."
        ),
        source_url=roster_url,
    )


def _yellowstone_build_session(roster_url: str) -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(
        max_retries=Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=(502, 503, 504),
            allowed_methods=None,
        )
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": roster_url,
        }
    )
    return session


def _fetch_yellowstone_roster_html(roster_url: str) -> list[YellowstoneRecord] | None:
    """Fetch the full-roster table through the ASP form, solving its math prompt.

    Returns None when the page cannot be read (browser-only challenge), in which
    case the caller falls back to the headless-browser path.
    """
    session = _yellowstone_build_session(roster_url)
    try:
        page_html = session.get(roster_url, timeout=45).text
        answer = _solve_prompt(page_html)
        token = _extract_csrf_token(page_html)
    except Exception:
        return None

    post_data = {"ViewFullRoster": "True", "Answer": answer, "action": "Search"}
    if token:
        post_data["csrfToken"] = token
    try:
        response = session.post(roster_url, data=post_data, timeout=45)
        response.raise_for_status()
        roster_rows = _parse_full_roster(response.text)
    except requests.RequestException:
        return None
    if not roster_rows:
        logger.warning("No Yellowstone roster rows found")
        return []
    return [_yellowstone_record_from_row(row, roster_url) for row in roster_rows]


def _extract_csrf_token(page_html: str) -> str:
    """Read the csrfToken the county's page injects into its form via JS."""
    match = re.search(r"i\.value\s*=\s*'([0-9a-f]{64})'", page_html)
    if match:
        return match.group(1)
    match = re.search(
        r'name="csrfToken"[^>]*value="([^"]+)"', page_html, re.IGNORECASE
    )
    return match.group(1) if match else ""


def _yellowstone_credentials(session: requests.Session, roster_url: str) -> tuple[str, str]:
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            page_html = session.get(roster_url, timeout=45).text
            return _solve_prompt(page_html), _extract_csrf_token(page_html)
        except Exception as exc:
            last_exc = exc
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Yellowstone credentials fetch failed: {last_exc}")


def _yellowstone_search_name(person_name: str) -> str:
    """Build the uppercase 'LAST, First' value the ASP search expects."""
    if "," in person_name:
        last, rest = person_name.split(",", 1)
        parts = rest.split()
        first = parts[0] if parts else ""
        return f"{last.strip().upper()}, {first.strip().upper()}"
    return person_name.strip().upper()


_YELLOWSTONE_THREAD_LOCAL = threading.local()

_YELLOWSTONE_UNAVAILABLE_THRESHOLD = 12


def _is_yellowstone_unavailable(exc: BaseException) -> bool:
    """True when a failure looks like a portal-wide outage, not one bad record."""
    text = f"{type(exc).__name__}: {exc}"
    return any(
        marker in text
        for marker in (
            "SSLError",
            "Unexpected EOF",
            "Max retries exceeded",
            "ConnectionError",
            "Connection reset",
            "RemoteDisconnected",
        )
    )


def _yellowstone_worker_session(roster_url: str) -> requests.Session:
    session = getattr(_YELLOWSTONE_THREAD_LOCAL, "session", None)
    if session is None:
        session = _yellowstone_build_session(roster_url)
        answer, token = _yellowstone_credentials(session, roster_url)
        _YELLOWSTONE_THREAD_LOCAL.session = session
        _YELLOWSTONE_THREAD_LOCAL.answer = answer
        _YELLOWSTONE_THREAD_LOCAL.token = token
    return session


def _yellowstone_enrich_record(
    record: YellowstoneRecord,
    roster_url: str,
    directory: str,
) -> tuple[YellowstoneRecord, BaseException | None]:
    try:
        return _yellowstone_enrich_record_impl(record, roster_url, directory), None
    except Exception as exc:
        logger.warning(
            "Yellowstone charge enrichment failed for %s: %s",
            record.person_name,
            exc,
        )
        # Drop the worker's session so the next record starts from a clean
        # form instead of reusing a session the county has already expired.
        _YELLOWSTONE_THREAD_LOCAL.session = None
        return record, exc


def _yellowstone_enrich_record_impl(
    record: YellowstoneRecord,
    roster_url: str,
    directory: str,
) -> YellowstoneRecord:
    session = _yellowstone_worker_session(roster_url)
    answer = _YELLOWSTONE_THREAD_LOCAL.answer
    token = _YELLOWSTONE_THREAD_LOCAL.token
    search_name = _yellowstone_search_name(record.person_name)
    detail_url: str | None = None

    for _ in range(2):
        try:
            response = session.post(
                roster_url,
                data={
                    "InmateName": search_name,
                    "BookingDate": "",
                    "Answer": answer,
                    "action": "Search",
                    "csrfToken": token,
                },
                timeout=45,
            )
            rows = _parse_search_result(response.text, directory)
        except requests.RequestException as exc:
            logger.warning("Yellowstone charge search failed for %s: %s", record.person_name, exc)
            rows = []
        if rows:
            detail_url = rows[0].get("detail_url")
            break
        answer, token = _yellowstone_credentials(session, roster_url)
        _YELLOWSTONE_THREAD_LOCAL.answer = answer
        _YELLOWSTONE_THREAD_LOCAL.token = token

    if not detail_url:
        return record

    try:
        detail = session.get(detail_url, timeout=45, headers={"Referer": directory})
        detail.raise_for_status()
        charges = _parse_charges(detail.text)
        if "official Yellowstone" not in charges:
            booking_number = record.booking_number
            booknum_match = re.search(r"Booknum=([^&]+)", detail_url)
            if booknum_match:
                booking_number = unquote(booknum_match.group(1))
            return replace(
                record,
                charges_summary=charges,
                source_url=detail_url,
                booking_number=booking_number,
            )
    except requests.RequestException as exc:
        logger.warning("Yellowstone charge detail failed for %s: %s", record.person_name, exc)
    return record


def _enrich_yellowstone_charges(
    records: list[YellowstoneRecord],
    roster_url: str,
    *,
    max_charge_lookups: int,
    request_delay_seconds: float,
) -> list[YellowstoneRecord]:
    directory = roster_url[: roster_url.rfind("/") + 1]
    if max_charge_lookups:
        pairs = list(enumerate(records))[:max_charge_lookups]
    else:
        # Skip records that already carry full charges so a later run converges
        # instead of re-requesting every inmate.
        pairs = [
            (index, record)
            for index, record in enumerate(records)
            if "official Yellowstone" not in record.charges_summary
        ]
    if not pairs:
        return records

    lock = threading.Lock()
    consecutive_unavailable = 0
    aborted = threading.Event()

    def work(indexed: tuple[int, YellowstoneRecord]) -> tuple[int, YellowstoneRecord]:
        index, record = indexed
        if aborted.is_set():
            return index, record
        enriched, error = _yellowstone_enrich_record(record, roster_url, directory)
        if error is not None and _is_yellowstone_unavailable(error):
            with lock:
                consecutive_unavailable += 1
                if consecutive_unavailable >= _YELLOWSTONE_UNAVAILABLE_THRESHOLD:
                    aborted.set()
        else:
            consecutive_unavailable = 0
        if request_delay_seconds:
            time.sleep(request_delay_seconds)
        return index, enriched

    workers = min(YELLOWSTONE_MAX_WORKERS, len(pairs))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(work, pairs))
    results.sort(key=lambda item: item[0])
    enriched_by_index = dict(results)
    return [enriched_by_index.get(index, record) for index, record in enumerate(records)]


def fetch_bookings(
    source_url: str | None = None,
    *,
    fetch_charges: bool = True,
    max_charge_lookups: int = 0,
    request_delay_seconds: float = 0.15,
) -> list[YellowstoneRecord]:
    """
    Fetch Yellowstone County jail bookings.

    Args:
        source_url: The roster URL.  If *None*, the URL is discovered from the
            sheriff homepage.
        fetch_charges: Whether to look up individual charge details.
        max_charge_lookups: Maximum number of inmates to fetch charges for
            (``0`` means no limit).
        request_delay_seconds: Sleep time between charge-lookup requests to
            avoid hammering the server.
    """
    roster_url = source_url or discover_roster_url()
    if not roster_url:
        raise RuntimeError("Could not discover Yellowstone roster URL")

    # Primary: the county publishes the roster as CSV — stable, complete and
    # free of the WAF/bot-check that the HTML search form enforces.
    records = _fetch_yellowstone_roster_csv(roster_url)
    if not records:
        records = _fetch_yellowstone_roster_html(roster_url)
        if records is None:
            try:
                return _fetch_via_browser(roster_url)
            except Exception as exc:
                logger.warning("Yellowstone browser fallback failed: %s", exc)
                return []
    if not records:
        logger.warning("No Yellowstone roster rows found")
        return []
    if not fetch_charges:
        return records
    return _enrich_yellowstone_charges(
        records,
        roster_url,
        max_charge_lookups=max_charge_lookups,
        request_delay_seconds=request_delay_seconds,
    )
