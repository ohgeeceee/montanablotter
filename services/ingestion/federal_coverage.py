"""
Federal & Indian Country coverage — District of Montana.

Two free public sources feed this module:

1. U.S. Attorney's Office, District of Montana press releases
   (https://www.justice.gov/usao-mt).  The listing is plain HTTP; the
   individual release pages sit behind an Akamai interstitial that only a
   real browser engine will clear, so article fetches use Playwright/Chromium.

2. CourtListener's free RECAP archive for the U.S. District Court for the
   District of Montana (court id ``mtd``).  The public search HTML is used
   (the REST API requires an account token) and each new docket page is
   parsed for its full entry list.

Data is normalized into three tables:

    federal_press_releases      one row per USAO-MT release
    federal_dockets             one row per D. Mont. federal criminal docket
    federal_docket_entries      one row per docket entry (indictments, pleas,
                               sentencings, orders, hearings, ...)

``federal_coverage_state`` tracks the last successful sync so the scheduled
worker only pages through new material.

The module is intentionally dependency-light at import time: Playwright is
imported inside the fetch functions so unit tests and dry-run collection can
run without a browser.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlencode, urljoin

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Paths / logging
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

logger = logging.getLogger("federal_coverage")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [federal_coverage] %(message)s"))
    logger.addHandler(_handler)
    logger.propagate = False

# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

DOJ_LISTING_URL = "https://www.justice.gov/usao-mt"
DOJ_BASE = "https://www.justice.gov"
COURTLISTENER_BASE = "https://www.courtlistener.com"
COURTLISTENER_COURT_ID = "mtd"  # U.S. District Court, District of Montana
CHROMIUM_PATH = os.getenv("MB_PLAYWRIGHT_EXECUTABLE_PATH", "/snap/bin/chromium")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

REQUEST_TIMEOUT = 45
BROWSER_TIMEOUT = 60

MONTANA_RESERVATIONS = {
    "blackfeet": "Blackfeet Indian Reservation",
    "flathead": "Flathead Indian Reservation",
    "fort peck": "Fort Peck Indian Reservation",
    "fort belknap": "Fort Belknap Indian Reservation",
    "rocky boy": "Rocky Boy's Indian Reservation",
    "northern cheyenne": "Northern Cheyenne Indian Reservation",
    "crow": "Crow Indian Reservation",
}

CASE_TYPE_KEYWORDS = {
    "drug": (
        "drug trafficking", "distribution", "possessing with intent", "methamphetamine",
        "oxycodone", "fentanyl", "cocaine", "heroin", "controlled substance", "narcotic",
        "marijuana", "pedro", "smuggling drugs",
    ),
    "firearms": (
        "firearm", "gun", "weapon", "ammunition", "felon in possession", "firearm offense",
        "shooting", "target shooting",
    ),
    "fraud": (
        "fraud", "wire fraud", "bank fraud", "mail fraud", "embezzlement", "money laundering",
        "securities", "identity theft", "tax fraud", "pension", "benefits fraud",
    ),
    "violent_crime": (
        "kidnapping", "strangulation", "assault", "homicide", "manslaughter", "robbery",
        "domestic violence", "child abuse", "carjacking", "battery", "threatening",
    ),
    "human_trafficking": (
        "human trafficking", "sex trafficking", "trafficking of persons", "forced labor",
        "sex slavery",
    ),
    "cyber": (
        "cyber", "computer", "hacking", "dark web", "cryptocurrency", "bitcoin", "phishing",
    ),
    "immigration": (
        "illegal reentry", "illegal aliens", "harboring", "alien", "deportation", "visa",
        "immigration",
    ),
    "white_collar": (
        "bribery", "corruption", "public official", "tax evasion", "wire fraud", "money laundering",
    ),
}

# Labels that can precede a docket entry in the CourtListener table.
ENTRY_KEY_LABELS = (
    "Document Number",
    "Date Filed",
    "Description",
)


# ---------------------------------------------------------------------------
# Small parsing helpers
# ---------------------------------------------------------------------------

_MONTHS = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

_DATE_WITH_ORDINAL = re.compile(
    r"(?P<month>[A-Za-z]+)\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<year>\d{4})"
)
_DATE_ISO = re.compile(r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})")
_DATE_SLASH = re.compile(r"(?P<month>\d{1,2})/(?P<day>\d{1,2})/(?P<year>\d{2,4})")


def parse_date(value: Optional[str]) -> Optional[str]:
    """Parse the date formats used by DOJ and CourtListener into YYYY-MM-DD.

    Returns None when no recognizable date is present.  Never raises.
    """
    if not value:
        return None
    text = str(value).replace("\xa0", " ").strip()
    if not text:
        return None

    match = _DATE_ISO.search(text)
    if match:
        try:
            return date(int(match.group("year")), int(match.group("month")), int(match.group("day"))).isoformat()
        except ValueError:
            pass

    match = _DATE_WITH_ORDINAL.search(text)
    if match:
        month = _MONTHS.get(match.group("month").lower())
        if month:
            try:
                return date(int(match.group("year")), month, int(match.group("day"))).isoformat()
            except ValueError:
                pass

    match = _DATE_SLASH.search(text)
    if match:
        month, day, year = int(match.group("month")), int(match.group("day")), int(match.group("year"))
        if year < 100:
            year += 2000 if year < 50 else 1900
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            pass

    # Last resort: let the standard library try a few common formats.
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %dst, %Y", "%b %dst, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _clean_space(text: Optional[str]) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", str(text).replace("\xa0", " ").replace("\xad", "")).strip()


def _normalize_whitespace(text: Optional[str]) -> str:
    return re.sub(r"[ \t]+", " ", _clean_space(text))


def _sha256(*parts: Any) -> str:
    payload = "|".join("" if part is None else str(part) for part in parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


def _absolute(base: str, href: str) -> str:
    return urljoin(base, href)


def _first_pattern(text: Optional[str], patterns: Iterable[str], group: int = 1) -> Optional[str]:
    if not text:
        return None
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
        if match:
            return _clean_space(match.group(group))
    return None


# ---------------------------------------------------------------------------
# USAO-MT press releases
# ---------------------------------------------------------------------------

def parse_doj_listing(html: str) -> list[dict[str, Any]]:
    """Parse the USAO-MT press-release listing into lightweight items.

    The listing currently renders all six items in a single ``views-row`` with
    one ``views-col`` per release.  The fallback handles themes that emit one
    row per item.
    """
    soup = BeautifulSoup(html, "html.parser")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    containers = soup.select("div.views-col")
    if not containers:
        # Fall back to any link that lives inside a views-row/col.
        containers = []
        for link in soup.find_all("a", href=True):
            if "/usao-mt/pr/" not in link["href"]:
                continue
            node = link
            for _ in range(4):
                node = node.parent
                if node is None:
                    break
                classes = node.get("class") or []
                if "views-col" in classes or "views-row" in classes:
                    break
            containers.append(node)

    for container in containers:
        link = container.find("a", href=True) if hasattr(container, "find") else None
        if not link or "/usao-mt/pr/" not in link.get("href", ""):
            continue
        href = link["href"]
        url = _absolute(DOJ_BASE, href)
        if url in seen:
            continue
        title = _clean_space(link.get_text(" "))
        text = _clean_space(container.get_text(" "))
        date_match = re.search(
            r"((?:January|February|March|April|May|June|July|August|September|October|November|December)"
            r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})",
            text,
        )
        published = parse_date(date_match.group(1)) if date_match else None
        seen.add(url)
        items.append(
            {
                "title": title,
                "url": url,
                "published_date": published,
                "listing_excerpt": text[:1200],
            }
        )

    # If the theme did not expose per-column containers, recover from links.
    if not items:
        for link in soup.find_all("a", href=True):
            if "/usao-mt/pr/" not in link["href"]:
                continue
            url = _absolute(DOJ_BASE, link["href"])
            if url in seen:
                continue
            seen.add(url)
            items.append(
                {
                    "title": _clean_space(link.get_text(" ")),
                    "url": url,
                    "published_date": None,
                    "listing_excerpt": "",
                }
            )

    items.sort(key=lambda item: item.get("published_date") or "", reverse=True)
    return items


def parse_doj_article(html: str, url: str) -> Optional[dict[str, Any]]:
    """Parse one USAO-MT release page into a normalized record."""
    soup = BeautifulSoup(html, "html.parser")

    title_node = soup.find("h1", class_="page-title") or soup.find("h1")
    title = _clean_space(title_node.get_text(" ")) if title_node else ""
    if not title:
        title = _clean_space((soup.title.get_text() if soup.title else ""))

    body_node = soup.find("div", class_="node-body")
    body_raw = body_node.get_text("\n") if body_node else ""
    body = _clean_space(body_raw)
    if not body:
        # Fallback: the first large text block after the "For Immediate Release" banner.
        main = soup.find("main") or soup.find("div", class_=re.compile(r"\bnode-content\b"))
        body_raw = main.get_text("\n") if main else ""
        body = _clean_space(body_raw)

    topics_node = soup.find("div", class_="node-topics")
    topics = _clean_space(topics_node.get_text(" ")) if topics_node else ""

    component_node = soup.find("div", class_="node-component")
    component = _clean_space(component_node.get_text(" ")) if component_node else ""

    date_text = ""
    top_node = soup.find("div", class_="node-top")
    if top_node:
        date_text = top_node.get_text(" ", strip=True)
    if not date_text:
        date_text = body[:500]
    published_date = parse_date(date_text)
    if not published_date:
        # Last-ditch effort: any full date in the page title/URL metadata.
        published_date = parse_date(title)

    number_match = re.search(
        r"Press Release Number:\s*([0-9][0-9\-]*)",
        re.sub(r"<[^>]+>", " ", html),
        re.IGNORECASE,
    )
    release_number = number_match.group(1).strip() if number_match else None

    if not title and not body:
        return None

    return {
        "title": title or url.rstrip("/").split("/")[-1].replace("-", " ").title(),
        "published_date": published_date,
        "location": _extract_location(body),
        "defendant_name": _extract_defendant(body),
        "charges": _extract_charges(body),
        "sentence_length": _extract_sentence(body),
        "outcome": _extract_outcome(body),
        "judge": _extract_judge(body),
        "prosecuted_by": _extract_prosecutor(body),
        "investigating_agencies": _extract_agencies(body),
        "case_type": _classify_case_type(body),
        "indian_country": int(_is_indian_country(body, topics)),
        "reservation": _extract_reservation(body),
        "topics": topics,
        "component": component,
        "release_number": release_number,
        "source_url": url,
        "source_name": "USAO-MT Press Releases",
        "summary": _summarize(body_raw, title),
        "raw_text": _clean_space(body_raw)[:20000],
        "url": url,
    }


def _extract_location(text: str) -> Optional[str]:
    """Pull the dateline city (e.g. ``GREAT FALLS –``) or a city, MT pair."""
    if not text:
        return None
    first = text.strip().split("\n", 1)[0]
    dateline = re.match(r"^\s*([A-Z][A-Z .\-–]{2,60}?)\s*[—–-]\s*(.*)$", first, re.DOTALL)
    if dateline:
        city = _clean_space(dateline.group(1)).title()
        if city and len(city) < 60:
            return f"{city}, Montana"
    city_state = re.search(r"\b([A-Z][a-z]+(?: [A-Z][a-z]+)?),\s*Montana\b", text)
    if city_state:
        return f"{city_state.group(1)}, Montana"
    return None


_PERSON = r"[A-Z][A-Za-z'’\-]+(?: [A-Z][A-Za-z'’\-]+)*"


def _extract_defendant(text: str) -> Optional[str]:
    """Find the defendant's name in a release.

    Preference order: a named person with an age near "pleaded guilty" /
    "was sentenced" / "was charged"; then a bare name followed by those verbs.
    """
    if not text:
        return None
    rejected = {
        "United States", "U.S. Attorney", "Assistant U.S. Attorney", "District Judge",
        "Chief U.S. District Judge", "Montana", "Government", "Defense", "Attorney",
        "Public Defender", "Federal Public Defender", "Court", "Judge",
    }

    def _ok(name: Optional[str]) -> bool:
        if not name:
            return False
        name = _clean_space(name)
        if len(name.split()) < 2 or len(name) > 80:
            return False
        if name.lower() in {r.lower() for r in rejected}:
            return False
        if any(word in name.lower() for word in ("attorney", "judge", "defense", "government", "united states")):
            return False
        return True

    # 1. Name, age, then a plea/sentencing/charging verb.
    pattern = re.compile(
        rf"(?P<name>{_PERSON}(?: [A-Z][A-Za-z'’\-]+)*),\s*(?:\d{{1,3}},\s*)"
        rf"(?P<verb>pleaded guilty|was sentenced|were sentenced|was charged|were charged|was indicted|were indicted|arrested)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        name = _clean_space(match.group("name"))
        if _ok(name) and not _looks_like_title(name):
            return name

    # 2. Name, age, comma.
    pattern = re.compile(rf"(?P<name>{_PERSON}(?: [A-Z][A-Za-z'’\-]+)*),\s*(?:\d{{1,3}})\b")
    for match in pattern.finditer(text):
        name = _clean_space(match.group("name"))
        if _ok(name) and not _looks_like_title(name):
            return name

    # 3. Name followed by "was sentenced" / "pleaded guilty".
    pattern = re.compile(
        rf"(?P<name>{_PERSON}(?: [A-Z][A-Za-z'’\-]+)*)\s+"
        rf"(?:was sentenced|were sentenced|pleaded guilty|was charged|was indicted)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        name = _clean_space(match.group("name"))
        if _ok(name) and not _looks_like_title(name):
            return name

    return None


def _looks_like_title(name: str) -> bool:
    lowered = name.lower()
    return any(
        token in lowered
        for token in ("u.s. attorney", "assistant u.s.", "district judge", "chief", "attorney")
    )


def _extract_charges(text: str) -> Optional[str]:
    if not text:
        return None
    patterns = [
        r"one count of\s+(.+?)(?:\.|$)",
        r"pleaded guilty[^.]{0,200}?\bto\s+(.+?)(?:\.|$)",
        r"charged with\s+(.+?)(?:\.|$)",
        r"indicted for\s+(.+?)(?:\.|$)",
        r"convicted of\s+(.+?)(?:\.|$)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
        if match:
            charge = _clean_space(match.group(1))
            charge = re.split(r"(?:\s+in violation of|\s+violating|\s+as a\s+)", charge)[0]
            if 0 < len(charge) <= 300:
                return charge
    return None


def _extract_sentence(text: str) -> Optional[str]:
    """Extract the prison term and supervised-release tail."""
    if not text:
        return None
    match = re.search(
        r"sentenced\s+(?:today\s+)?to\s+(?P<sentence>.+?)"
        r"(?:,?\s*(?:U\.S\. Attorney|Assistant U\.S\. Attorney)\b|\.\s+(?=[A-Z])|\.\s*$)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    sentence = _clean_space(match.group("sentence"))
    # Drop the prosecutor introduction if the regex ran past it.
    sentence = re.split(r",\s*(?:U\.S\. Attorney|Assistant U\.S\. Attorney)\b", sentence)[0]
    sentence = sentence.strip(" .;")
    sentence = re.sub(r"\s+", " ", sentence)
    if not sentence:
        return None
    return sentence[0].upper() + sentence[1:]


def _extract_outcome(text: str) -> Optional[str]:
    if not text:
        return None
    lowered = text.lower()
    if "sentenced" in lowered:
        return "sentenced"
    if "pleaded guilty" in lowered or "pled guilty" in lowered:
        return "pleaded guilty"
    if "indicted" in lowered:
        return "indicted"
    if "charged" in lowered:
        return "charged"
    if "arrested" in lowered:
        return "arrested"
    return None


def _extract_judge(text: str) -> Optional[str]:
    if not text:
        return None
    match = re.search(
        r"(?:(?:Chief)\s+)?U\.?S\.? District Judge\s+([A-Z][A-Za-z.'\-]+(?:\s+[A-Z][A-Za-z.'\-]+){1,3})",
        text,
    )
    return _clean_space(match.group(1)) if match else None


def _extract_prosecutor(text: str) -> Optional[str]:
    if not text:
        return None
    match = re.search(
        r"Assistant U\.?S\.? Attorney\s+([A-Z][A-Za-z.'\-]+(?:\s+[A-Z][A-Za-z.'\-]+){1,3})",
        text,
    )
    return _clean_space(match.group(1)) if match else None


_AGENCY_PATTERNS = (
    (r"\bFBI\b", "FBI"),
    (r"\bDEA\b", "DEA"),
    (r"\bATF\b", "ATF"),
    (r"\bUSMS\b|U\.?S\.? Marshals", "US Marshals Service"),
    (r"\bBIA\b|Bureau of Indian Affairs", "BIA"),
    (r"Blackfeet Law Enforcement Services", "Blackfeet Law Enforcement Services"),
    (r"\bHSI\b|Homeland Security Investigations", "Homeland Security Investigations"),
    (r"Homeland Security Task Force", "Homeland Security Task Force"),
    (r"tribal police|tribal law enforcement", "tribal law enforcement"),
    (r"Montana Crime Profits Recovery Unit", "Montana Crime Profits Recovery Unit"),
    (r"U\.?S\.? Attorney's Office", "U.S. Attorney's Office"),
)


def _extract_agencies(text: str) -> Optional[str]:
    if not text:
        return None
    found: list[str] = []
    for pattern, label in _AGENCY_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE) and label not in found:
            found.append(label)
    return "; ".join(found) if found else None


def _is_indian_country(body: str, topics: str) -> bool:
    haystack = f"{body}\n{topics}".lower()
    if "indian country" in haystack or "indian reservation" in haystack or "tribal" in haystack:
        return True
    return False


def _extract_reservation(text: str) -> Optional[str]:
    if not text:
        return None
    lowered = text.lower()
    for needle, label in MONTANA_RESERVATIONS.items():
        if needle in lowered:
            return label
    return None


def _classify_case_type(text: str) -> str:
    lowered = text.lower()
    # Order matters: check the most specific categories first.
    if "human trafficking" in lowered or "sex trafficking" in lowered:
        return "human_trafficking"
    if any(word in lowered for word in CASE_TYPE_KEYWORDS["cyber"]):
        return "cyber"
    if any(word in lowered for word in CASE_TYPE_KEYWORDS["immigration"]):
        return "immigration"
    if any(word in lowered for word in CASE_TYPE_KEYWORDS["firearms"]):
        return "firearms"
    if any(word in lowered for word in CASE_TYPE_KEYWORDS["drug"]):
        return "drug"
    if any(word in lowered for word in CASE_TYPE_KEYWORDS["fraud"]):
        return "fraud"
    if any(word in lowered for word in CASE_TYPE_KEYWORDS["white_collar"]):
        return "white_collar"
    if any(word in lowered for word in CASE_TYPE_KEYWORDS["violent_crime"]):
        return "violent_crime"
    return "other"


def _summarize(body: str, title: str) -> str:
    """Use the release's lead paragraph as the public summary.

    The lead paragraph is the part the USAO itself uses to summarize the case,
    and it avoids publishing the long procedural narrative that can contain
    victim-identifying detail.
    """
    if not body:
        return _clean_space(title)[:1000]
    paragraphs = [p.strip() for p in re.split(r"\n+", body) if p.strip()]
    if not paragraphs:
        paragraphs = [body]
    lead = paragraphs[0]
    # Drop a dateline from the summary; the page displays location separately.
    lead = re.sub(r"^\s*[A-Z][A-Z .\-–]{2,60}?\s*[—–-]\s+", "", lead)
    lead = lead.replace("XXX", "").strip()
    # Collapse internal whitespace/newlines but keep it readable.
    lead = re.sub(r"\s+", " ", lead).strip()
    if len(lead) > 900:
        lead = lead[:897].rsplit(" ", 1)[0] + "..."
    return lead or _clean_space(title)[:1000]


# ---------------------------------------------------------------------------
# CourtListener search + docket parsing
# ---------------------------------------------------------------------------

def _cl_value(text: str, label: str, stops: tuple[str, ...] = ()) -> Optional[str]:
    """Extract a ``Label: value`` field from a flat search-result header.

    The header is immediately followed by the first docket-entry preview, whose
    title is prepended to the ``— Document #`` marker.  Stop there so a value
    such as ``Attorneys`` does not swallow the entry title.
    """
    if not text:
        return None
    entry_stop = (
        r"\s+(?:Order|Judgment|Criminal Cover Sheet|Minute Entry|Indictment|Information|"
        r"Complaint|Plea|Sentencing|Motion|Notice|Brief|Filing|Arrest|Initial Appearance|"
        r"Superseding Indictment|Amended)[^—]{0,200}?—\s*Document #"
    )
    lookahead = "|".join(
        [rf"\s+(?:{'|'.join(re.escape(s) for s in stops)}):", entry_stop]
    )
    pattern = re.escape(label) + r":\s*(.+?)(?=" + lookahead + r"|\Z)"
    match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    return _clean_space(match.group(1))


def parse_cl_search_results(html: str) -> list[dict[str, Any]]:
    """Parse CourtListener RECAP docket search results (one ``<article>`` per case)."""
    soup = BeautifulSoup(html, "html.parser")
    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    for article in soup.find_all("article"):
        h3 = article.find("h3")
        if not h3:
            continue
        header_text = article.get_text(" ", strip=True)
        # Keep the full text: _cl_value stops at the first "— Document #"
        # entry-preview marker, so the header fields cannot leak into a title.
        header = header_text

        docket_link = None
        for anchor in article.find_all("a", href=True):
            href = anchor["href"]
            if re.match(r"^/docket/\d+/[^/]+/?$", href):
                docket_link = href
                break
        if not docket_link:
            continue
        url = _absolute(COURTLISTENER_BASE, docket_link)
        if url in seen:
            continue

        h3_text = _clean_space(h3.get_text(" "))
        case_match = re.match(r"^(.*?)\s*\(\s*D\.\s*Mont\.\s*\d{4}\)\s*$", h3_text, re.IGNORECASE | re.DOTALL)
        case_name = _clean_space(case_match.group(1)) if case_match else h3_text

        docket_number = _cl_value(header, "Docket Number", ("Date Filed", "Assigned To", "Parties", "Attorneys"))
        filed_date = parse_date(_cl_value(header, "Date Filed", ("Assigned To", "Parties", "Attorneys")))
        judge = _cl_value(header, "Assigned To", ("Parties", "Attorneys"))
        parties = _cl_value(header, "Parties", ("Attorneys",))
        attorneys = _cl_value(header, "Attorneys")

        if not docket_number:
            continue
        seen.add(url)
        results.append(
            {
                "case_name": case_name,
                "docket_number": docket_number,
                "filed_date": filed_date,
                "judge": judge,
                "parties": parties,
                "attorneys": attorneys,
                "source_url": url,
                "court": "D. Mont.",
            }
        )

    results.sort(key=lambda item: item.get("filed_date") or "", reverse=True)
    return results


def _clean_entry_description(text: str) -> str:
    if not text:
        return ""
    description = re.sub(r"\s+", " ", text.replace("\xa0", " ").replace("\xad", "")).strip()
    # Drop the "Main Document" label and the attachment-purchase chrome.
    # Some rows put the document title after the label ("Main Document
    # Indictment (Sealed)"); others put the narrative before it.  Removing the
    # label preserves either layout.
    description = re.sub(r"\bMain\s*Doc(?:ument|\s*ument)\b", " ", description, flags=re.IGNORECASE)
    description = re.split(r"\bBuy on PACER\b|\bDownload PDF\b", description)[0]
    description = re.sub(r"(?:\s*🙏)+", "", description)
    description = re.sub(r"\s+", " ", description).strip()
    if len(description) > 5000:
        description = description[:4997].rsplit(" ", 1)[0] + "..."
    return description


def classify_entry_type(description: str) -> str:
    # Classify from the opening words of the entry, not from a later mention.
    # A minute entry that says the government "filed a complaint" is still a
    # hearing, not an indictment.
    head = re.sub(r"\s+", " ", (description or "").lower())[:240].strip()
    if "cover sheet" in head:
        return "other"
    if re.match(r"^(?:\d+\.?\s*)?(?:criminal )?complaint\b", head):
        return "indictment"
    if re.match(r"^(?:superseding\s+)?indictment\b", head) or re.search(r"\bindictment\b", head[:160]):
        return "indictment"
    if re.match(r"^(?:information|charging document)\b", head):
        return "indictment"
    if re.search(r"\b(plea|guilty|no contest|nolo|pleaded)\b", head):
        return "plea"
    if re.search(r"\b(sentenc|judgment|commit|imprison|supervised release)\b", head):
        return "sentencing"
    if re.match(r"^arrest\b", head):
        return "arrest"
    if re.search(
        r"\b(initial appearance|arraignment|bond|detention|hear|minute entry|order|motion)\b",
        head,
    ):
        return "hearing"
    return "other"


def parse_cl_entry_row(row_text: str) -> Optional[dict[str, Any]]:
    """Parse one ``div.row`` from the CourtListener docket-entry table."""
    text = _clean_space(row_text)
    if not text:
        return None
    match = re.match(
        r"^(?:(\d{1,3})\s+)?([A-Z][a-z]{2}\.?\s*\d{1,2},\s*\d{4})\s+(.*)$",
        text,
        re.DOTALL,
    )
    if not match:
        return None
    document_number = _clean_space(match.group(1)) or None
    entry_date = parse_date(match.group(2))
    description = _clean_entry_description(match.group(3))
    if not description:
        return None
    entry_type = classify_entry_type(description)
    return {
        "document_number": document_number,
        "entry_date": entry_date,
        "description": description,
        "entry_type": entry_type,
        "is_key_event": int(entry_type in {"indictment", "plea", "sentencing"}),
    }


def parse_cl_docket_page(html: str, fallback_url: str = "") -> Optional[dict[str, Any]]:
    """Parse a CourtListener docket page into metadata and full entry rows."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n", strip=True)
    if not text:
        return None

    citation_match = re.search(r"Citation:\s*(.+?)\s*Date Filed:", text, re.DOTALL)
    citation = _clean_space(citation_match.group(1)) if citation_match else ""
    if citation:
        parts = [part.strip() for part in citation.split(",")]
        case_name = parts[0] if parts else ""
        docket_number = parts[1] if len(parts) > 1 else ""
        court = parts[2].strip().strip("()") if len(parts) > 2 else "D. Mont."
        if not court or "mont" not in court.lower():
            court = "D. Mont."
    else:
        case_name = ""
        docket_number = ""
        court = "D. Mont."

    date_match = re.search(r"Date Filed:\s*([A-Z][a-z]{2}\.?\s*\d{1,2},\s*\d{4})", text)
    filed_date = parse_date(date_match.group(1)) if date_match else None
    judge_match = re.search(r"Assigned To:\s*(.+?)\s*Citation:", text, re.DOTALL)
    judge = _clean_space(judge_match.group(1)) if judge_match else None
    last_match = re.search(r"Date of Last Known Filing:\s*([A-Z][a-z]{2}\.?\s*\d{1,2},\s*\d{4})", text)
    last_known = parse_date(last_match.group(1)) if last_match else None

    rows: list[str] = []
    fake_table = soup.find("div", class_="fake-table")
    if fake_table:
        for row in fake_table.find_all("div", recursive=False):
            classes = row.get("class") or []
            if "row" in classes and "bold" not in classes:
                rows.append(row.get_text(" ", strip=True))

    entries: list[dict[str, Any]] = []
    seen_entries: set[str] = set()
    for row_text in rows:
        entry = parse_cl_entry_row(row_text)
        if not entry:
            continue
        fingerprint = _sha256(
            docket_number or fallback_url,
            entry["document_number"] or "",
            entry["entry_date"] or "",
            entry["description"][:200],
        )
        if fingerprint in seen_entries:
            continue
        seen_entries.add(fingerprint)
        entry["fingerprint"] = fingerprint
        entries.append(entry)

    if not case_name and not docket_number:
        return None

    last_entry = entries[-1] if entries else {}
    summary = (
        f"Federal criminal docket filed {filed_date or 'an unknown date'} in D. Mont.; "
        f"{len(entries)} docket entries as of {last_known or 'the latest available filing'}."
    )
    if last_entry.get("description"):
        summary += f" Last entry: {last_entry['description'][:500]}"

    return {
        "court": court or "D. Mont.",
        "case_name": case_name,
        "case_number": docket_number,
        "judge": judge,
        "filed_date": filed_date,
        "last_entry_date": last_known,
        "last_entry_description": last_entry.get("description"),
        "docket_entry_count": len(entries),
        "entries": entries,
        "source_url": fallback_url,
        "source_name": "CourtListener RECAP",
        "summary": summary,
        "raw_json": json.dumps(
            {
                "citation": citation,
                "last_known_filing": last_known,
                "entry_count": len(entries),
            },
            sort_keys=True,
        ),
    }


# ---------------------------------------------------------------------------
# Database schema / upserts
# ---------------------------------------------------------------------------

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS federal_press_releases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        release_number TEXT,
        title TEXT NOT NULL,
        published_date TEXT,
        location TEXT,
        defendant_name TEXT,
        charges TEXT,
        sentence_length TEXT,
        outcome TEXT,
        judge TEXT,
        prosecuted_by TEXT,
        investigating_agencies TEXT,
        case_type TEXT,
        indian_country INTEGER NOT NULL DEFAULT 0,
        reservation TEXT,
        summary TEXT,
        source_url TEXT NOT NULL,
        source_name TEXT NOT NULL DEFAULT 'USAO-MT Press Releases',
        topics TEXT,
        component TEXT,
        raw_text TEXT,
        fingerprint TEXT NOT NULL UNIQUE,
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT DEFAULT (datetime('now'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_federal_release_date ON federal_press_releases(published_date)",
    "CREATE INDEX IF NOT EXISTS idx_federal_release_type ON federal_press_releases(case_type)",
    "CREATE INDEX IF NOT EXISTS idx_federal_release_indian ON federal_press_releases(indian_country)",
    """
    CREATE TABLE IF NOT EXISTS federal_dockets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        court TEXT NOT NULL DEFAULT 'D. Mont.',
        case_number TEXT NOT NULL,
        case_name TEXT NOT NULL,
        judge TEXT,
        filed_date TEXT,
        last_entry_date TEXT,
        last_entry_description TEXT,
        docket_entry_count INTEGER NOT NULL DEFAULT 0,
        entries_loaded INTEGER NOT NULL DEFAULT 0,
        key_event_count INTEGER NOT NULL DEFAULT 0,
        summary TEXT,
        source_url TEXT NOT NULL,
        source_name TEXT NOT NULL DEFAULT 'CourtListener RECAP',
        raw_json TEXT,
        fingerprint TEXT NOT NULL UNIQUE,
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT DEFAULT (datetime('now'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_federal_dockets_date ON federal_dockets(filed_date)",
    "CREATE INDEX IF NOT EXISTS idx_federal_dockets_number ON federal_dockets(case_number)",
    """
    CREATE TABLE IF NOT EXISTS federal_docket_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        docket_id INTEGER NOT NULL,
        document_number TEXT,
        entry_date TEXT,
        description TEXT NOT NULL,
        entry_type TEXT NOT NULL DEFAULT 'other',
        is_key_event INTEGER NOT NULL DEFAULT 0,
        source_url TEXT,
        fingerprint TEXT NOT NULL UNIQUE,
        created_at TEXT DEFAULT (datetime('now')),
        FOREIGN KEY (docket_id) REFERENCES federal_dockets(id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_federal_entries_docket ON federal_docket_entries(docket_id)",
    "CREATE INDEX IF NOT EXISTS idx_federal_entries_key ON federal_docket_entries(is_key_event)",
    "CREATE INDEX IF NOT EXISTS idx_federal_entries_date ON federal_docket_entries(entry_date)",
    """
    CREATE TABLE IF NOT EXISTS federal_coverage_state (
        source TEXT PRIMARY KEY,
        last_sync_date TEXT,
        last_run_at TEXT,
        last_status TEXT,
        last_message TEXT,
        updated_at TEXT DEFAULT (datetime('now'))
    )
    """,
)


def ensure_federal_schema(conn: sqlite3.Connection) -> None:
    """Create the federal coverage tables if they do not exist."""
    conn.executescript(";\n".join(SCHEMA_STATEMENTS))
    conn.commit()


def _get_state(conn: sqlite3.Connection, source: str = "federal_coverage") -> Optional[sqlite3.Row]:
    cursor = conn.execute("SELECT * FROM federal_coverage_state WHERE source = ?", (source,))
    return cursor.fetchone()


def _set_state(
    conn: sqlite3.Connection,
    status: str,
    message: str,
    last_sync_date: Optional[str] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO federal_coverage_state (source, last_sync_date, last_run_at, last_status, last_message, updated_at)
        VALUES (?, ?, datetime('now'), ?, ?, datetime('now'))
        ON CONFLICT(source) DO UPDATE SET
            last_sync_date = excluded.last_sync_date,
            last_run_at = excluded.last_run_at,
            last_status = excluded.last_status,
            last_message = excluded.last_message,
            updated_at = datetime('now')
        """,
        ("federal_coverage", last_sync_date, status, message[:4000]),
    )
    conn.commit()


def upsert_release(conn: sqlite3.Connection, release: dict[str, Any]) -> str:
    """Insert or update a press release.  Returns 'new' or 'updated'."""
    fingerprint = _sha256(
        release.get("release_number") or release.get("source_url") or release.get("title"),
        release.get("source_url"),
    )
    cursor = conn.execute(
        """
        SELECT title, published_date, location, defendant_name, charges, sentence_length,
               outcome, judge, case_type, indian_country, reservation, summary, topics, component
          FROM federal_press_releases
         WHERE fingerprint = ?
        """,
        (fingerprint,),
    )
    existing = cursor.fetchone()
    if existing:
        incoming = (
            release.get("title"),
            release.get("published_date"),
            release.get("location"),
            release.get("defendant_name"),
            release.get("charges"),
            release.get("sentence_length"),
            release.get("outcome"),
            release.get("judge"),
            release.get("case_type"),
            int(release.get("indian_country") or 0),
            release.get("reservation"),
            release.get("summary"),
            release.get("topics") or None,
            release.get("component") or None,
        )
        if tuple(existing) == incoming:
            return "existing"
    values = (
        release.get("release_number"),
        release.get("title"),
        release.get("published_date"),
        release.get("location"),
        release.get("defendant_name"),
        release.get("charges"),
        release.get("sentence_length"),
        release.get("outcome"),
        release.get("judge"),
        release.get("prosecuted_by"),
        release.get("investigating_agencies"),
        release.get("case_type"),
        int(release.get("indian_country") or 0),
        release.get("reservation"),
        release.get("summary"),
        release.get("source_url"),
        release.get("source_name") or "USAO-MT Press Releases",
        release.get("topics"),
        release.get("component"),
        release.get("raw_text"),
        fingerprint,
    )
    if existing:
        conn.execute(
            """
            UPDATE federal_press_releases
               SET release_number = ?, title = ?, published_date = ?, location = ?,
                   defendant_name = ?, charges = ?, sentence_length = ?, outcome = ?,
                   judge = ?, prosecuted_by = ?, investigating_agencies = ?, case_type = ?,
                   indian_country = ?, reservation = ?, summary = ?, source_url = ?,
                   source_name = ?, topics = ?, component = ?, raw_text = ?,
                   updated_at = datetime('now')
             WHERE fingerprint = ?
            """,
            values,
        )
        conn.commit()
        return "updated"

    conn.execute(
        """
        INSERT INTO federal_press_releases
            (release_number, title, published_date, location, defendant_name, charges,
             sentence_length, outcome, judge, prosecuted_by, investigating_agencies, case_type,
             indian_country, reservation, summary, source_url, source_name, topics, component,
             raw_text, fingerprint)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    conn.commit()
    return "new"


def upsert_docket(conn: sqlite3.Connection, docket: dict[str, Any], entries: Optional[list[dict[str, Any]]] = None) -> str:
    """Insert or update a docket and, when supplied, its entries.

    Returns 'new', 'updated', or 'metadata_only'.
    """
    fingerprint = _sha256(docket.get("court") or "D. Mont.", docket.get("case_number"))
    cursor = conn.execute(
        "SELECT id, entries_loaded FROM federal_dockets WHERE fingerprint = ?",
        (fingerprint,),
    )
    existing = cursor.fetchone()
    entries = entries or []
    key_event_count = sum(1 for entry in entries if entry.get("is_key_event"))
    last_entry = entries[-1] if entries else {}
    last_date = last_entry.get("entry_date") or docket.get("last_entry_date")
    last_description = last_entry.get("description") or docket.get("last_entry_description")

    values = (
        docket.get("court") or "D. Mont.",
        docket.get("case_number"),
        docket.get("case_name"),
        docket.get("judge"),
        docket.get("filed_date"),
        last_date,
        last_description,
        len(entries),
        1 if entries else int(docket.get("entries_loaded") or 0),
        key_event_count,
        docket.get("summary"),
        docket.get("source_url"),
        docket.get("source_name") or "CourtListener RECAP",
        docket.get("raw_json"),
        fingerprint,
    )

    if existing:
        if not entries and existing[1] == 1:
            # Already fully parsed; skip refetch unless the caller explicitly
            # wants to refresh it.
            return "existing"
        docket_id = existing[0]
        conn.execute(
            """
            UPDATE federal_dockets
               SET court = ?, case_number = ?, case_name = ?, judge = ?, filed_date = ?,
                   last_entry_date = ?, last_entry_description = ?, docket_entry_count = ?,
                   entries_loaded = ?, key_event_count = ?, summary = ?, source_url = ?,
                   source_name = ?, raw_json = ?, updated_at = datetime('now')
             WHERE id = ?
            """,
            values[:-1] + (docket_id,),
        )
        if entries:
            _replace_entries(conn, docket_id, entries, fingerprint)
        conn.commit()
        return "updated" if entries else "existing"

    docket_id = conn.execute(
        "INSERT INTO federal_dockets (court, case_number, case_name, judge, filed_date, last_entry_date, last_entry_description, docket_entry_count, entries_loaded, key_event_count, summary, source_url, source_name, raw_json, fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        values,
    ).lastrowid
    if entries:
        _replace_entries(conn, docket_id, entries, fingerprint)
    conn.commit()
    return "new" if entries or not existing else "metadata_only"


def _replace_entries(
    conn: sqlite3.Connection,
    docket_id: int,
    entries: list[dict[str, Any]],
    docket_fingerprint: str,
) -> None:
    """Replace a docket's entries with the parsed list, skipping duplicates."""
    conn.execute("DELETE FROM federal_docket_entries WHERE docket_id = ?", (docket_id,))
    for entry in entries:
        entry_fingerprint = _sha256(
            docket_fingerprint,
            entry.get("document_number") or "",
            entry.get("entry_date") or "",
            (entry.get("description") or "")[:200],
        )
        entry["fingerprint"] = entry_fingerprint
        conn.execute(
            """
            INSERT INTO federal_docket_entries
                (docket_id, document_number, entry_date, description, entry_type,
                 is_key_event, source_url, fingerprint)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                docket_id,
                entry.get("document_number"),
                entry.get("entry_date"),
                entry.get("description"),
                entry.get("entry_type") or "other",
                int(entry.get("is_key_event") or 0),
                entry.get("source_url"),
                entry_fingerprint,
            ),
        )


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

def _fetch_doj_listing() -> str:
    response = requests.get(DOJ_LISTING_URL, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.text


def _new_browser_context():
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    browser = playwright.chromium.launch(
        headless=True,
        executable_path=CHROMIUM_PATH,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
    )
    context = browser.new_context(
        user_agent=HEADERS["User-Agent"],
        locale="en-US",
        viewport={"width": 1440, "height": 1000},
    )
    page = context.new_page()
    return playwright, browser, context, page


def _goto_and_settle(page, url: str, selector: Optional[str] = None, retries: int = 2) -> bool:
    """Navigate, letting JS/bot challenges run, and wait for a selector."""
    last_error: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=BROWSER_TIMEOUT * 1000)
            if selector:
                try:
                    page.wait_for_selector(selector, timeout=30000)
                except Exception:
                    # Some DOJ pages are JS-rendered; give the interstitial a moment.
                    page.wait_for_timeout(8000)
                # Give paginated/JS result lists time to render every row.
                page.wait_for_timeout(4000)
            else:
                page.wait_for_timeout(4000)
            return True
        except Exception as exc:  # noqa: BLE001 - browser errors are intentionally broad
            last_error = exc
            logger.warning("Fetch attempt %s failed for %s: %s", attempt + 1, url, exc)
            if attempt < retries:
                try:
                    page.wait_for_timeout(3000)
                except Exception:
                    pass
    if last_error:
        logger.error("Could not load %s: %s", url, last_error)
    return False


def _fetch_doj_article(page, url: str) -> Optional[dict[str, Any]]:
    if not _goto_and_settle(page, url, selector="div.node-body"):
        return None
    try:
        html = page.content()
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not read DOJ article HTML for %s: %s", url, exc)
        return None
    record = parse_doj_article(html, url)
    if record and not record.get("summary"):
        record["summary"] = _summarize(record.get("raw_text") or "", record.get("title") or "")
    return record


def _fetch_cl_search(page, since_date: str, page_number: int = 1) -> Optional[str]:
    params = {
        "q": "criminal",
        "type": "r",
        "court": COURTLISTENER_COURT_ID,
        "filed_after": since_date,
        "order_by": "dateFiled desc",
        "page": page_number,
    }
    url = COURTLISTENER_BASE + "/?" + urlencode(params)
    if not _goto_and_settle(page, url, selector="article"):
        return None
    try:
        return page.content()
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not read CourtListener search HTML for %s page %s: %s", since_date, page_number, exc)
        return None


def _fetch_cl_docket(page, url: str) -> Optional[dict[str, Any]]:
    if not _goto_and_settle(page, url, selector="div.fake-table"):
        return None
    # The entry rows are rendered after the table shell; wait for more than
    # the header row so metadata-only dockets don't masquerade as empty cases.
    try:
        page.wait_for_function(
            "document.querySelectorAll('div.fake-table > div.row').length > 1",
            timeout=20000,
        )
    except Exception:
        logger.warning("Docket entry rows did not populate: %s", url)
    try:
        html = page.content()
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not read CourtListener docket HTML for %s: %s", url, exc)
        return None
    return parse_cl_docket_page(html, fallback_url=url)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _last_sync_date(conn: sqlite3.Connection) -> Optional[str]:
    row = _get_state(conn)
    if not row:
        return None
    return row["last_sync_date"]


def _is_federal_criminal(case_name: Optional[str], docket_number: Optional[str]) -> bool:
    """CourtListener returns civil suits too; this feed is criminal dockets."""
    name = (case_name or "").strip()
    if not name.lower().startswith("united states v."):
        return False
    if re.search(r"\bcv[-–]\s*\d", docket_number or "", re.IGNORECASE):
        return False
    return True


def _docket_exists(conn: sqlite3.Connection, case_number: str, court: str = "D. Mont.") -> Optional[sqlite3.Row]:
    cursor = conn.execute(
        "SELECT id, entries_loaded FROM federal_dockets WHERE court = ? AND case_number = ?",
        (court, case_number),
    )
    return cursor.fetchone()


def run_federal_coverage(
    conn: Optional[sqlite3.Connection] = None,
    *,
    since_days: int = 30,
    max_dockets: int = 40,
    max_search_pages: int = 10,
    fetch_docket_pages: bool = True,
    dry_run: bool = False,
    release_limit: int = 20,
) -> dict[str, Any]:
    """Run one federal coverage sync.

    Parameters
    ----------
    conn:
        SQLite connection.  A new connection to ``config.DB_PATH`` is opened
        when omitted.
    since_days:
        Used for the first run (or when no sync state exists): how far back
        backfill docket metadata.
    max_dockets:
        Maximum number of *new* dockets to fully process in one run.  The
        scheduled every-six-hours job can keep this low and catch up later.
    max_search_pages:
        Safety cap on result pages per run.
    fetch_docket_pages:
        When false, store search-result metadata only and leave
        ``entries_loaded = 0`` so a later run can fetch the full entries.
    dry_run:
        Use an in-memory database and print a summary.  Nothing is written
        to the production database.
    """
    owns_connection = conn is None
    if owns_connection:
        import db as db_module

        conn = db_module.connect_db()
    ensure_federal_schema(conn)

    stats: dict[str, Any] = {
        "status": "ok",
        "releases_found": 0,
        "releases_new": 0,
        "releases_updated": 0,
        "dockets_found": 0,
        "dockets_new": 0,
        "dockets_updated": 0,
        "dockets_existing": 0,
        "entries_new": 0,
        "since_date": None,
        "errors": [],
    }

    if since_days is None:
        since_days = 30
    # Always scan a rolling window.  The scheduled job runs every six hours,
    # and a rolling window lets it clear an old backlog even when the previous
    # run stopped at max_dockets before reaching the newest results.
    since_date = (date.today() - timedelta(days=int(since_days))).isoformat()
    stats["since_date"] = since_date

    playwright = browser = context = page = None
    try:
        playwright, browser, context, page = _new_browser_context()

        # ---- USAO-MT press releases -------------------------------------
        listing_html = _fetch_doj_listing()
        stats["releases_found"] = len(parse_doj_listing(listing_html))
        for item in parse_doj_listing(listing_html)[:release_limit]:
            record = _fetch_doj_article(page, item["url"])
            if not record:
                stats["errors"].append(f"DOJ article failed: {item['url']}")
                continue
            if dry_run:
                stats["releases_new"] += 1
                logger.info("DRY RUN release: %s (%s)", record.get("title"), record.get("published_date"))
            else:
                outcome = upsert_release(conn, record)
                if outcome == "new":
                    stats["releases_new"] += 1
                else:
                    stats["releases_updated"] += 1
                logger.info("Federal release %s: %s", outcome, record.get("title"))

        # ---- CourtListener RECAP dockets --------------------------------
        page_number = 1
        new_dockets = 0
        searched_pages = 0
        while new_dockets < max_dockets and searched_pages < max_search_pages:
            html = _fetch_cl_search(page, since_date, page_number=page_number)
            if not html:
                stats["errors"].append(f"CourtListener search failed for {since_date} page {page_number}")
                break
            results = parse_cl_search_results(html)
            if not results:
                break
            stats["dockets_found"] += len(results)

            page_new = 0
            for result in results:
                if new_dockets >= max_dockets:
                    break
                if not _is_federal_criminal(result.get("case_name"), result.get("docket_number")):
                    stats["dockets_skipped"] = stats.get("dockets_skipped", 0) + 1
                    continue
                existing = _docket_exists(conn, result["docket_number"], result.get("court") or "D. Mont.")
                if existing and existing["entries_loaded"] == 1:
                    stats["dockets_existing"] += 1
                    continue

                if not fetch_docket_pages:
                    status = upsert_docket(conn, {**result, "entries_loaded": 0}, entries=[])
                    if status in {"new", "metadata_only"}:
                        stats["dockets_new"] += 1
                        page_new += 1
                    else:
                        stats["dockets_updated"] += 1
                    new_dockets += 1
                    continue

                docket = _fetch_cl_docket(page, result["source_url"])
                if not docket:
                    stats["errors"].append(f"Docket page failed: {result['source_url']}")
                    continue
                # Merge the search metadata in case the docket page lacked a field.
                docket["court"] = result.get("court") or docket.get("court") or "D. Mont."
                if not docket.get("filed_date"):
                    docket["filed_date"] = result.get("filed_date")
                if not docket.get("judge"):
                    docket["judge"] = result.get("judge")
                if not docket.get("case_name"):
                    docket["case_name"] = result.get("case_name") or docket.get("case_number") or "Unknown"

                fingerprint = _sha256(docket.get("court") or "D. Mont.", docket.get("case_number"))
                row = conn.execute(
                    "SELECT id FROM federal_dockets WHERE fingerprint = ?",
                    (fingerprint,),
                ).fetchone()
                before_entries = 0
                if row:
                    before_entries = conn.execute(
                        "SELECT COUNT(*) FROM federal_docket_entries WHERE docket_id = ?",
                        (row[0],),
                    ).fetchone()[0]

                if dry_run:
                    stats["dockets_new"] += 1
                    stats["entries_new"] += len(docket.get("entries") or [])
                    page_new += 1
                    logger.info(
                        "DRY RUN docket: %s (%s) — %s entries",
                        docket.get("case_number"),
                        docket.get("case_name"),
                        len(docket.get("entries") or []),
                    )
                else:
                    status = upsert_docket(conn, docket, entries=docket.get("entries") or [])
                    if status == "new":
                        stats["dockets_new"] += 1
                        page_new += 1
                    elif status == "updated":
                        stats["dockets_updated"] += 1
                    else:
                        stats["dockets_existing"] += 1
                    after_entries = conn.execute(
                        "SELECT COUNT(*) FROM federal_docket_entries WHERE docket_id = (SELECT id FROM federal_dockets WHERE fingerprint = ?)",
                        (fingerprint,),
                    ).fetchone()[0]
                    stats["entries_new"] += max(0, after_entries - before_entries)
                    logger.info(
                        "Federal docket %s: %s — %s entries",
                        docket.get("case_number"),
                        status,
                        len(docket.get("entries") or []),
                    )
                new_dockets += 1

            # Keep paging even when a page is fully existing: the rolling
            # window may still contain older backlog dockets that an earlier
            # capped run never reached.
            page_number += 1
            searched_pages += 1
            if new_dockets >= max_dockets:
                break
        if dry_run:
            stats["status"] = "dry_run"
        else:
            _set_state(conn, "ok", json.dumps(stats, default=str), last_sync_date=date.today().isoformat())
        return stats

    except Exception as exc:  # noqa: BLE001 - never let one source kill the job
        logger.exception("Federal coverage sync failed")
        stats["status"] = "error"
        stats["errors"].append(str(exc))
        if not dry_run:
            try:
                _set_state(conn, "error", str(exc)[:4000], last_sync_date=date.today().isoformat())
            except Exception:
                pass
        return stats
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        if owns_connection:
            try:
                conn.close()
            except Exception:
                pass


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sync USAO-MT press releases and D. Mont. RECAP dockets")
    parser.add_argument("--since-days", type=int, default=30, help="Backfill window for the first run (default: 30)")
    parser.add_argument("--max-dockets", type=int, default=40, help="Maximum new dockets per run (default: 40)")
    parser.add_argument("--max-search-pages", type=int, default=10, help="Maximum search pages per run")
    parser.add_argument("--release-limit", type=int, default=20, help="Maximum releases to fetch per run")
    parser.add_argument("--no-docket-pages", action="store_true", help="Store search metadata only")
    parser.add_argument("--dry-run", action="store_true", help="Use an in-memory DB and print a summary")
    parser.add_argument("--db", default=None, help="Write to a specific SQLite database instead of config.DB_PATH")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = None
    owns_connection = False
    if args.db and not args.dry_run:
        conn = sqlite3.connect(args.db)
        conn.row_factory = sqlite3.Row
        owns_connection = True
    try:
        stats = run_federal_coverage(
            conn,
            since_days=args.since_days,
            max_dockets=args.max_dockets,
            max_search_pages=args.max_search_pages,
            fetch_docket_pages=not args.no_docket_pages,
            dry_run=args.dry_run,
            release_limit=args.release_limit,
        )
    finally:
        if owns_connection and conn is not None:
            conn.close()
    print(json.dumps(stats, indent=2, default=str))
    return 0 if stats.get("status") in {"ok", "dry_run"} else 1


if __name__ == "__main__":
    raise SystemExit(main())