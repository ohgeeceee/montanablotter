"""Canonical date handling for blotter records.

``records.date`` historically mixes ``YYYY-MM-DD`` (newer writes), ``MM/DD/YY``
(GCSO/whitefish PDFs) and occasionally malformed/ambiguous values.  Sorting and
displaying the raw column lexicographically is wrong: ``'12/21/26'`` sorts before
``'2026-12-15'`` because ``'1' < '2'``.

This module is the single source of truth for:

* parsing a stored date into a canonical ``YYYY-MM-DD`` sort key,
* flagging values that cannot be parsed safely (never guessed), and
* rendering a human-readable display value.

Ambiguous values such as ``12/21/2`` (one-digit year: 2002 vs 2026?) are kept
verbatim, get a NULL sort key, and are flagged ``ambiguous`` so a human can
review them.  They are never silently rewritten.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Optional, Tuple

STATUS_OK = "ok"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_INVALID = "invalid"
STATUS_EMPTY = "empty"

_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
# M/D/YY, MM/DD/YY, M/D/YYYY, MM/DD/YYYY (single or double digit parts).
# The year alternation is ordered longest-first so '26' does not get truncated.
_MDY_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4}|\d{2}|\d{1})$")

# Two-digit years are pivoted like the rest of the codebase: 00-49 -> 2000s,
# 50-99 -> 1900s.  A single-digit year is deliberately NOT pivoted because the
# century is genuinely ambiguous (e.g. '12/21/2' could be 2002 or 2026).
_TWO_DIGIT_CENTURY_BREAK = 50


def parse_record_date(value: Optional[str]) -> Tuple[str, str]:
    """Return ``(iso_sort_key, status)`` for a stored record date.

    ``iso_sort_key`` is ``YYYY-MM-DD`` when the value is unambiguously parsed,
    otherwise ``''``.  ``status`` is one of ``ok``, ``ambiguous``, ``invalid``,
    or ``empty``.
    """
    raw = "" if value is None else str(value).strip()
    if not raw:
        return "", STATUS_EMPTY

    match = _ISO_RE.match(raw)
    if match:
        try:
            parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return "", STATUS_INVALID
        return parsed.isoformat(), STATUS_OK

    match = _MDY_RE.match(raw)
    if not match:
        return raw, STATUS_INVALID

    month, day, year_text = int(match.group(1)), int(match.group(2)), match.group(3)
    if len(year_text) == 1:
        # One-digit year: preserve the original and flag for human review.
        return "", STATUS_AMBIGUOUS

    year = int(year_text)
    if len(year_text) == 2:
        year += 2000 if year < _TWO_DIGIT_CENTURY_BREAK else 1900
    try:
        parsed = date(year, month, day)
    except ValueError:
        return "", STATUS_INVALID
    return parsed.isoformat(), STATUS_OK


def date_sort_key(value: Optional[str]) -> str:
    """Convenience wrapper returning only the canonical sort key ('' if none)."""
    return parse_record_date(value)[0]


def canonical_record_values(value: Optional[str]) -> Tuple[str, Optional[str], str]:
    """Return ``(stored_date, date_sort, date_parse_status)`` for a write.

    Unambiguous dates are stored canonically as ISO; ambiguous/invalid/empty
    values are preserved verbatim with a NULL sort key and a review status so
    ingestion never guesses a date.
    """
    iso, status = parse_record_date(value)
    if status == STATUS_OK:
        return iso, iso, STATUS_OK
    return (value or ""), None, status


def format_display_date(value: Optional[str], status: Optional[str] = None) -> str:
    """Return a display-friendly date.

    ISO and M/D/YY values render as ``Dec 20, 2026``.  Ambiguous/invalid/empty
    values are returned verbatim (or ``'—'`` for empty) so nothing is hidden or
    guessed; callers can use ``date_parse_status`` to add a review badge.
    """
    raw = "" if value is None else str(value).strip()
    if not raw:
        return "—"
    if status in (STATUS_AMBIGUOUS, STATUS_INVALID):
        return raw
    iso, parsed_status = parse_record_date(raw)
    if parsed_status != STATUS_OK:
        return raw
    try:
        parsed = date.fromisoformat(iso)
    except ValueError:
        return raw
    return f"{parsed.strftime('%b')} {parsed.day}, {parsed.year}"