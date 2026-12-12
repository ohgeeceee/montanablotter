"""Deterministic booking-to-case matching with explicit confidence tiers.

Only ``high`` links are eligible for public display. ``medium`` and ``low``
remain review candidates; the pipeline can keep them in the review queue but
never presents them as the same person.
"""
from __future__ import annotations

from .identity import (
    charge_overlap,
    names_compatible,
    normalize_dob,
    numbers_match,
    parse_date,
    split_person_name,
)

HIGH = "high"
MEDIUM = "medium"
LOW = "low"
REJECTED = "rejected"
NONE = "none"


def match_booking_to_case(booking: dict, case: dict) -> dict:
    """Compare one jail booking row to one court case row.

    Both inputs are mapping-like (sqlite3.Row works). The result includes the
    score, reasons, and the evidence flags used by the public UI.
    """
    booking_name = split_person_name(booking.get("person_name"))
    case_name = split_person_name(case.get("defendant_name"))

    compatible, reason = names_compatible(booking_name, case_name)
    if not compatible:
        return {"confidence": NONE, "score": 0, "reasons": [reason], "evidence": {}}

    score = 40
    reasons = ["full name compatible"]
    evidence = {"name": True}

    booking_dob = normalize_dob(booking.get("date_of_birth"))
    case_dob = normalize_dob(case.get("date_of_birth"))
    dob_match = bool(booking_dob and case_dob and booking_dob == case_dob)
    if booking_dob and case_dob:
        if dob_match:
            score += 40
            reasons.append("date of birth matches")
            evidence["dob"] = True
        else:
            return {
                "confidence": REJECTED,
                "score": 0,
                "reasons": ["date of birth differs"],
                "evidence": {"dob": False},
            }
    else:
        reasons.append("date of birth not available on both sides")

    booking_county = (booking.get("county_name") or "").strip()
    case_county = (case.get("original_court") or "").strip()
    county_match = bool(booking_county and case_county and _county_equal(booking_county, case_county))
    if county_match:
        score += 15
        reasons.append("county matches")
        evidence["county"] = True
    elif booking_county and case_county:
        score -= 25
        reasons.append("county differs")
        evidence["county"] = False

    booking_at = parse_date(booking.get("booking_at"))
    filed_at = parse_date(case.get("filed_date"))
    date_proximity = False
    date_within_year = False
    if booking_at and filed_at:
        delta = (filed_at - booking_at).days
        if -30 <= delta <= 30:
            score += 25
            date_proximity = True
            reasons.append("booking within 30 days of filing")
            evidence["date"] = "proximity"
        elif 0 <= delta <= 365:
            score += 10
            date_within_year = True
            reasons.append("booking within 12 months of filing")
            evidence["date"] = "within_year"
        else:
            score -= 10
            reasons.append("booking outside filing window")
            evidence["date"] = "outside"
    else:
        reasons.append("booking or filing date missing")
        evidence["date"] = "missing"

    overlap = charge_overlap(booking.get("charges_summary"), case.get("charges_text"))
    if overlap["strong"]:
        score += 25
        reasons.append("charges overlap (MCA section or distinctive keyword)")
        evidence["charges"] = "strong"
    elif overlap["count"]:
        score += 10
        reasons.append("partial charge overlap")
        evidence["charges"] = "partial"
    else:
        score -= 15
        reasons.append("no charge overlap")
        evidence["charges"] = "none"

    number_match = numbers_match(booking.get("booking_number"), case.get("original_case_number"))
    if number_match:
        score += 100
        reasons.append("case/booking number matches")
        evidence["number"] = True

    if number_match:
        confidence = HIGH
    elif dob_match and score >= 85:
        confidence = HIGH
    elif (
        score >= 85
        and evidence.get("charges") == "strong"
        and evidence.get("county") is True
        and evidence.get("date") in {"proximity", "within_year"}
    ):
        confidence = HIGH
    elif score >= 60:
        confidence = MEDIUM
    else:
        confidence = LOW

    return {
        "confidence": confidence,
        "score": max(0, min(100, score)),
        "reasons": reasons,
        "evidence": evidence,
        "overlap": overlap,
    }


def _county_equal(left: str, right: str) -> bool:
    from .identity import normalize_county

    a, b = normalize_county(left), normalize_county(right)
    if not a or not b:
        return False
    if a == b:
        return True
    # Lewis & Clark / Lewis and Clark, and common shorthand.
    aliases = {
        "lewis and clark": {"lewis and clark", "lewis clark"},
        "yellowstone": {"yellowstone"},
        "missoula": {"missoula"},
    }
    for _canonical, variants in aliases.items():
        if a in variants and b in variants:
            return True
    return False