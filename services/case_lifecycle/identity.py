"""Name/date/charge normalization for identity-sensitive matching.

The rules here intentionally favor false negatives: a candidate that cannot be
verified stays in review, while a wrong link is a public-record error.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
_MCA_RE = re.compile(r"\b(\d{1,2}\s*-\s*\d{1,2}\s*-\s*\d{1,2})\b")
_WORD_RE = re.compile(r"[a-z][a-z\-]{3,}")

_STOPWORDS = {
    "about", "above", "after", "against", "along", "already", "although",
    "always", "another", "because", "before", "being", "between", "both",
    "cannot", "court", "charges", "charge", "criminal", "dating", "done",
    "alleged", "failure", "following", "failing", "first", "second", "third",
    "felony", "misdemeanor", "offense", "offences", "person", "public",
    "servant", "staff", "their", "there", "these", "those", "through",
    "vehicle", "vehicles", "warrant", "while", "with", "without",
}


def _norm_token(token: str) -> str:
    return (token or "").lower().replace("&", "and").strip(".,;:")


def _is_suffix(token: str) -> bool:
    return _norm_token(token) in _SUFFIXES


def split_person_name(value: str | None) -> dict[str, str]:
    """Split 'Last, First Middle' or 'First Middle Last' into parts.

    Returns lowercased display text plus a ``suffix``. Unknown formats fall
    back to a last-token reading; the matcher still requires a full name.
    """
    raw = (value or "").strip()
    empty = {"last": "", "first": "", "middle": "", "suffix": "", "full": raw}
    if not raw:
        return empty

    suffix = ""
    if "," in raw:
        last_part, rest = raw.split(",", 1)
        last_tokens = last_part.split()
        if last_tokens and _is_suffix(last_tokens[-1]):
            suffix = _norm_token(last_tokens.pop())
        last = " ".join(last_tokens)
        first_tokens = rest.split()
    else:
        tokens = raw.split()
        if len(tokens) == 1:
            last = tokens[0]
            first_tokens: list[str] = []
        else:
            if _is_suffix(tokens[-1]) and len(tokens) > 2:
                suffix = _norm_token(tokens.pop())
            last = tokens[-1]
            first_tokens = tokens[:-1]

    if first_tokens and _is_suffix(first_tokens[-1]):
        token_suffix = _norm_token(first_tokens.pop())
        suffix = suffix or token_suffix

    first = first_tokens[0] if first_tokens else ""
    middle = " ".join(first_tokens[1:]) if len(first_tokens) > 1 else ""
    return {
        "last": _norm_token(last),
        "first": _norm_token(first),
        "middle": _norm_token(middle),
        "suffix": suffix,
        "full": raw,
    }


def _middle_tokens(middle: str) -> list[str]:
    return [t for t in (middle or "").split() if t]


def names_compatible(a: dict[str, str], b: dict[str, str]) -> tuple[bool, str]:
    """Return (compatible, reason). Middle initials may stand for full names."""
    if not a["last"] or not b["last"]:
        return False, "missing last name"
    if a["last"] != b["last"]:
        return False, "last name differs"

    af, bf = a["first"], b["first"]
    if af and bf:
        if af == bf:
            pass
        elif len(af) == 1 and len(bf) == 1 and af == bf:
            pass
        elif len(af) == 1 and bf.startswith(af):
            pass
        elif len(bf) == 1 and af.startswith(bf):
            pass
        else:
            return False, "first name differs"
    elif af or bf:
        return False, "first name missing on one side"

    am, bm = _middle_tokens(a["middle"]), _middle_tokens(b["middle"])
    if am and bm:
        if am == bm:
            pass
        elif (
            am[0] == bm[0]
            or (len(am[0]) == 1 and bm[0].startswith(am[0]))
            or (len(bm[0]) == 1 and am[0].startswith(bm[0]))
        ):
            pass
        else:
            return False, "middle name differs"
    # A missing middle name is allowed; it is a common data gap, not a mismatch.

    if a["suffix"] and b["suffix"] and a["suffix"] != b["suffix"]:
        return False, "suffix differs"
    return True, "name compatible"


def normalize_county(value: str | None) -> str:
    text = (value or "").lower()
    text = text.replace("&", " and ")
    text = re.sub(r"\b(county|district|district court|justice court)\b", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = (value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:19], fmt).date()
        except ValueError:
            continue
    return None


def normalize_dob(value: Any) -> str | None:
    parsed = parse_date(value)
    return parsed.isoformat() if parsed else None


def _mca_set(text: str | None) -> set[str]:
    return {re.sub(r"\s+", "-", m.group(1)).lower() for m in _MCA_RE.finditer(text or "")}


def _keywords(text: str | None) -> set[str]:
    return {
        word
        for word in _WORD_RE.findall((text or "").lower())
        if word not in _STOPWORDS
    }


def charge_overlap(left: str | None, right: str | None) -> dict[str, Any]:
    """Compare MCA sections first, then shared offense keywords.

    ``strong`` means an MCA section match or a distinctive keyword (not a
    generic word such as 'criminal' or 'charge').
    """
    left_mcas, right_mcas = _mca_set(left), _mca_set(right)
    if left_mcas and right_mcas:
        common = sorted(left_mcas & right_mcas)
        if common:
            return {"count": len(common), "strong": True, "mcas": common, "keywords": []}

    left_words, right_words = _keywords(left), _keywords(right)
    common = sorted(left_words & right_words)
    generic = {"criminal", "offense", "offences", "charge", "charges", "traffic",
               "felony", "misdemeanor", "person", "public", "servant"}
    strong = any(len(word) >= 6 and word not in generic for word in common)
    return {"count": len(common), "strong": strong, "mcas": [], "keywords": common[:10]}


def numbers_match(booking_number: str | None, case_number: str | None) -> bool:
    """Compare case/booking numbers when both sides carry a usable token."""
    def core(value: str | None) -> str:
        return re.sub(r"[^a-z0-9]", "", (value or "").lower())

    left, right = core(booking_number), core(case_number)
    if not left or not right:
        return False
    if left == right:
        return True
    # Permit a trailing/leading jurisdiction prefix, e.g. ADC 22-585 vs 22-585.
    if len(left) >= 5 and left.endswith(right):
        return True
    if len(right) >= 5 and right.endswith(left):
        return True
    return False