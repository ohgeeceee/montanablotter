"""Canonical sorting and display for record times.

Raw ``records.time`` text is preserved for audit/review; ``time_sort`` is a
canonical HH:MM:SS key used for same-date ordering.  Unparseable values keep
their raw text and get a NULL sort plus a status so they sort last and can be
reviewed rather than guessed.
"""

import re
from datetime import datetime

STATUS_OK = "ok"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_INVALID = "invalid"
STATUS_EMPTY = "empty"

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AP]M)?$", re.IGNORECASE)


def parse_record_time(value):
    """Return ``(time_sort, status)``; ``time_sort`` is HH:MM:SS or empty."""
    raw = "" if value is None else str(value).strip()
    if not raw:
        return "", STATUS_EMPTY
    match = _TIME_RE.match(raw)
    if not match:
        return "", STATUS_INVALID
    hour = int(match.group(1))
    minute = int(match.group(2))
    second = int(match.group(3) or 0)
    meridiem = (match.group(4) or "").upper()
    if meridiem:
        if not 1 <= hour <= 12:
            return "", STATUS_INVALID
        if meridiem == "PM" and hour != 12:
            hour += 12
        elif meridiem == "AM" and hour == 12:
            hour = 0
    else:
        if hour > 23:
            return "", STATUS_INVALID
        # A single-digit hour without a meridiem is ambiguous (7:00 could be AM
        # or PM); the 24-hour feed uses two-digit hours, so flag it for review.
        if len(match.group(1)) == 1:
            return "", STATUS_AMBIGUOUS
    if minute > 59 or second > 59:
        return "", STATUS_INVALID
    return f"{hour:02d}:{minute:02d}:{second:02d}", STATUS_OK


def canonical_record_time_values(value):
    """Return ``(raw_time, time_sort, status)`` for a record insert."""
    sort, status = parse_record_time(value)
    return value, (None if status != STATUS_OK else sort), status


def format_display_time(value, status=None):
    """Format a time for humans; ambiguous/invalid values stay verbatim."""
    raw = "" if value is None else str(value).strip()
    if status == STATUS_OK and raw:
        sort, _ = parse_record_time(raw)
        try:
            parsed = datetime.strptime(sort, "%H:%M:%S")
        except ValueError:
            return raw
        hour12 = parsed.hour % 12 or 12
        suffix = "AM" if parsed.hour < 12 else "PM"
        if parsed.second:
            return f"{hour12}:{parsed.minute:02d}:{parsed.second:02d} {suffix}"
        return f"{hour12}:{parsed.minute:02d} {suffix}"
    if status == STATUS_EMPTY:
        return "—"
    return raw or "—"