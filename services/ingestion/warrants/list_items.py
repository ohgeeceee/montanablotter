"""Parse OpenCities-style warrant lists rendered as HTML ``<li>`` items."""

from __future__ import annotations

import logging
import re

from services.ingestion.warrants.html_table import normalize_person_name, slugify
from services.ingestion.warrants.models import WarrantRecord

logger = logging.getLogger(__name__)

_ITEM_RE = re.compile(r"<(li|p)\b[^>]*>(.*?)</\1\s*>", re.IGNORECASE | re.DOTALL)
_INNER_TAG_RE = re.compile(r"<[^>]+>")
_NAV_NOISE = {
    "home",
    "contact us",
    "search",
    "menu",
    "skip to content",
}

# Paragraph markup on OpenCities pages includes civic navigation text that
# happens to contain a comma ("Public Works Road, Bridge and Signs"). Reject
# any candidate whose surname half is built from these words.
_NON_PERSON_WORDS = {
    "public",
    "works",
    "road",
    "roads",
    "bridge",
    "bridges",
    "signs",
    "department",
    "office",
    "offices",
    "services",
    "county",
    "city",
    "state",
    "court",
    "courts",
    "commission",
    "commissioners",
}


def looks_like_warrant_name(value: str) -> bool:
    value = value.strip()
    if not value or len(value) > 80:
        return False
    if value.lower() in _NAV_NOISE:
        return False
    if "," not in value:
        return False
    last, first = value.split(",", 1)
    last = last.strip()
    first = first.strip()
    if not last or not first:
        return False
    if not re.match(r"^[A-Za-z][A-Za-z' \-.]+$", last):
        return False
    if not re.match(r"^[A-Za-z][A-Za-z' \-.]+$", first):
        return False
    if any(token.lower().strip(".") in _NON_PERSON_WORDS for token in last.split()):
        return False
    return True


def parse_li_warrant_list(
    page_html: str,
    *,
    county: str,
    source_url: str,
    source_prefix: str,
    city: str = "",
    issued_by: str = "",
) -> list[WarrantRecord]:
    """Extract warrant records from ``<li>Last, First</li>`` or ``<p>Last, First</p>`` markup.

    OpenCities sites switch between list and paragraph markup without notice:
    Lewis and Clark County moved from ``<li>`` items to ``<p>`` items inside
    letter-headed sections, which silently produced zero records until the
    parser handled both.
    """
    records: list[WarrantRecord] = []
    seen: set[str] = set()

    for match in _ITEM_RE.finditer(page_html or ""):
        name = _INNER_TAG_RE.sub(" ", match.group(2))
        name = re.sub(r"\s+", " ", name).strip()
        if not looks_like_warrant_name(name):
            continue

        person_name = normalize_person_name(name)
        slug = slugify(person_name)
        source_record_id = f"{source_prefix}:{slug}"
        if source_record_id in seen:
            counter = 2
            while f"{source_record_id}:{counter}" in seen:
                counter += 1
            source_record_id = f"{source_record_id}:{counter}"
        seen.add(source_record_id)

        records.append(
            WarrantRecord(
                source_record_id=source_record_id,
                county=county,
                city=city,
                person_name=person_name,
                charges_text="Active warrant",
                issued_by=issued_by,
                source_url=source_url,
            )
        )

    logger.info("Parsed %d warrant record(s) from list markup at %s", len(records), source_url)
    return records
