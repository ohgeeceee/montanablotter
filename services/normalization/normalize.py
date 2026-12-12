"""End-to-end normalization for blotter records and jail bookings.

A normalization result has two parts:

* the statutory/NIBRS tag (``mca_section``, ``nibrs_code``, ...), and
* the originating agency (``agency_name``/``agency_source``).

The tag comes from an explicit MCA citation when one is present, otherwise
from conservative keyword inference against the MBCC crosswalk.  The agency
comes from the raw text when it names one, then from the ingest source
config, then from the blotter filename/county jurisdiction.  ``Unknown
agency`` is only used when none of those can produce a name.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from .crosswalk import Crosswalk, CrosswalkRow, load_crosswalk, load_crosswalk_meta
from .text import (
    Statute,
    clean_charge_text,
    correct_typos,
    extract_statutes,
    keyword_rule_for,
)

CROSSWALK_VERSION = "MTIBRS v2026.2"
NORMALIZATION_VERSION = "2026-12-12.4"
STATUS_NORMALIZED = "normalized"
STATUS_PARTIAL = "partial"
STATUS_UNMAPPED = "unmapped"


@dataclass
class NormalizationResult:
    normalized_charge: str
    mca_section: str | None = None
    mca_statute: str | None = None
    nibrs_code: str | None = None
    nibrs_category: str | None = None
    nibrs_against: str | None = None
    mtibrs_code: str | None = None
    ncic_codes: str | None = None
    match_basis: str = "unmapped"
    confidence: float = 0.0
    status: str = STATUS_UNMAPPED
    notes: str = ""
    additional_sections: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "normalized_charge": self.normalized_charge,
            "mca_section": self.mca_section,
            "mca_statute": self.mca_statute,
            "nibrs_code": self.nibrs_code,
            "nibrs_category": self.nibrs_category,
            "nibrs_against": self.nibrs_against,
            "mtibrs_code": self.mtibrs_code,
            "ncic_codes": self.ncic_codes,
            "match_basis": self.match_basis,
            "confidence": self.confidence,
            "status": self.status,
            "notes": self.notes,
            "additional_sections": self.additional_sections,
        }


@dataclass(frozen=True)
class AgencyResult:
    name: str
    source: str
    confidence: float


def build_vocabulary(crosswalk: Crosswalk) -> set[str]:
    words: set[str] = set()
    for row in crosswalk.rows:
        text = f"{row.mca_description} {row.mca_code}"
        for token in re.findall(r"[A-Za-z][A-Za-z\-']+", text.upper()):
            if len(token) >= 4:
                words.add(token)
        for phrase in (
            "DRIVING UNDER THE INFLUENCE", "UNDER THE INFLUENCE", "SIMPLE ASSAULT",
            "AGGRAVATED ASSAULT", "PARTNER OR FAMILY", "DOMESTIC ASSAULT",
            "ALL OTHER LARCENY", "STOLEN PROPERTY", "RECEIVING STOLEN",
            "MOTOR VEHICLE THEFT", "DISORDERLY CONDUCT", "CRIMINAL ENDANGERMENT",
            "SEXUAL ASSAULT", "UNLAWFUL IMPRISONMENT", "POCKET PICKING",
            "PURSE SNATCHING", "SHOPLIFTING", "EMBEZZLEMENT", "EXTORTION",
            "BLACKMAIL", "ARSON", "TRESPASS", "BURGLARY", "ROBBERY",
            "PROSTITUTION", "GAMBLING", "LOITERING", "CURFEW", "KIDNAPPING",
            "NEGLIGENT MANSLAUGHTER", "MANSLAUGHTER", "MURDER", "HOMICIDE",
            "IDENTITY THEFT", "CREDIT CARD", "WIRE FRAUD", "WELFARE FRAUD",
            "IMPERSONATION", "DRUG EQUIPMENT", "NARCOTIC",
        ):
            if phrase in text.upper():
                words.add(phrase)
    return words


def _result_from_row(
    crosswalk: Crosswalk,
    row: CrosswalkRow,
    *,
    statute: Statute | None,
    basis: str,
    confidence: float,
    cleaned: str,
    notes: str,
    additional: list[str],
) -> NormalizationResult:
    name, against = crosswalk.nibrs_name(row.nibrs_code)
    return NormalizationResult(
        normalized_charge=cleaned,
        mca_section=row.section or (statute.section if statute else None),
        mca_statute=row.nibrs_mca or (statute.full if statute else None),
        nibrs_code=row.nibrs_code,
        nibrs_category=name,
        nibrs_against=against or row.crime_against or None,
        mtibrs_code=row.mtibrs_code or None,
        ncic_codes=row.ncic_codes or None,
        match_basis=basis,
        confidence=confidence,
        status=STATUS_NORMALIZED,
        notes=notes,
        additional_sections=additional,
    )


def normalize_text(
    raw: str | None,
    crosswalk: Crosswalk | None = None,
    vocabulary: set[str] | None = None,
) -> NormalizationResult:
    """Normalize one charge string.

    Explicit MCA citations are authoritative.  If the text has no MCA cite,
    a small set of offense keywords is allowed to infer the best crosswalk
    row; anything else remains ``unmapped`` rather than being guessed.
    """

    crosswalk = crosswalk or load_crosswalk()
    vocabulary = vocabulary if vocabulary is not None else build_vocabulary(crosswalk)
    cleaned = clean_charge_text(raw)
    if not cleaned:
        return NormalizationResult(
            normalized_charge="",
            status=STATUS_UNMAPPED,
            match_basis="empty",
            notes="No charge text.",
        )

    # CAD free text is full of typos; correct them before matching.  The
    # cleaned text still retains the original offense wording for display.
    corrected = correct_typos(cleaned, vocabulary)
    statutes = extract_statutes(corrected)

    if statutes:
        # If a record carries several citations (common in jail bail/hold
        # text), prefer the first one the crosswalk actually maps rather
        # than letting an unrelated bail/court code block normalization.
        mapped = []
        for statute in statutes:
            candidate = crosswalk.lookup_statute(statute, hint=cleaned)
            if candidate.row is not None:
                mapped.append((statute, candidate))
        if not mapped:
            primary = statutes[0]
            lookup = crosswalk.lookup_statute(primary, hint=cleaned)
        else:
            # Prefer the first charge with a real NIBRS category over a
            # catch-all 90Z row when a booking lists several offenses.
            preferred = [(statute, candidate) for statute, candidate in mapped
                         if candidate.row.nibrs_code != "90Z"]
            primary, lookup = preferred[0] if preferred else mapped[0]

        additional: list[str] = []
        for statute in statutes[1:]:
            if statute.full.lower() not in {item.lower() for item in additional}:
                additional.append(statute.full)

        if lookup.row is not None:
            notes = "" if lookup.basis == "explicit_statute" else f"Matched on {lookup.basis}."
            if additional:
                notes = (notes + " Additional MCA sections: " + "; ".join(additional)).strip()
            return _result_from_row(
                crosswalk,
                lookup.row,
                statute=primary,
                basis=lookup.basis,
                confidence=lookup.confidence,
                cleaned=cleaned,
                notes=notes,
                additional=additional,
            )

        # An MCA cite exists but the crosswalk has no row for it.  Do not
        # keyword-guess over an explicit statute; report the partial result.
        notes = f"MCA {primary.section} was found but is not in the v2026.2 crosswalk."
        if additional:
            notes += " Additional MCA sections: " + "; ".join(additional)
        return NormalizationResult(
            normalized_charge=cleaned,
            mca_section=primary.section,
            mca_statute=primary.full,
            match_basis="mca_not_in_crosswalk",
            confidence=0.0,
            status=STATUS_PARTIAL,
            notes=notes,
            additional_sections=additional,
        )

    inferred = crosswalk.infer_keyword(corrected)
    if inferred is not None:
        row, basis, confidence = inferred
        notes = ""
        if basis == "keyword_rule":
            notes = "Inferred from offense keyword; no MCA cite in the source text."
        else:
            notes = "Inferred from offense description keywords; confirm against the CAD narrative."
        return _result_from_row(
            crosswalk,
            row,
            statute=None,
            basis=basis,
            confidence=confidence,
            cleaned=cleaned,
            notes=notes,
            additional=[],
        )

    return NormalizationResult(
        normalized_charge=cleaned,
        match_basis="unmapped",
        confidence=0.0,
        status=STATUS_UNMAPPED,
        notes="No MCA citation or offense keyword matched the v2026.2 crosswalk.",
    )


# -- agency resolution -----------------------------------------------------

_AGENCY_ALIASES = {
    "MCSO": "Missoula County Sheriff's Office",
    "MPD": "Missoula Police Department",
    "HSO": "Helena Police Department",
    "FPD": "Great Falls Police Department",
    "YPD": "Yellowstone County Sheriff's Office",
    "KPD": "Kalispell Police Department",
    "LPD": "Lewistown Police Department",
    "WPD": "Whitefish Police Department",
    "RPD": "Roundup Police Department",
    "TPD": "Thompson Falls Police Department",
    "OPD": "Polson Police Department",
    "SPD": "Shelby Police Department",
}

_CITY_AGENCIES = {
    "whitefish": "City of Whitefish Police Department",
    "bozeman": "Bozeman Police Department",
    "helena": "Helena Police Department",
    "greatfalls": "Great Falls Police Department",
    "billings": "Billings Police Department",
    "butte": "Butte Police Department",
    "kalispell": "Kalispell Police Department",
    "missoula": "Missoula County Sheriff's Office",
    "lewisandclark": "Lewis and Clark County Sheriff's Office",
    "lewis-clark": "Lewis and Clark County Sheriff's Office",
}


def _title_case_county(county: str) -> str:
    value = (county or "").strip().replace("_", " ").replace("-", " ")
    value = re.sub(r"\s+", " ", value).title()
    if value.endswith(" County"):
        value = value[: -len(" County")]
    return value


def _county_sheriff(county: str) -> str:
    name = _title_case_county(county)
    if not name or name.lower() in {"unknown", "montana"}:
        return "Unknown agency"
    if name.lower().endswith("county"):
        return f"{name} Sheriff's Office"
    return f"{name} County Sheriff's Office"


def _clean_agency_capture(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    # "PD / 12-11-2026" -> "PD"; "MCSO/Smith, Coleton" -> "MCSO".
    value = re.split(r"\s+/\s+|\s+\|\s+|;\s*", value, maxsplit=1)[0]
    if "/" in value:
        first = value.split("/", 1)[0].strip()
        if re.fullmatch(r"[A-Za-z]{2,6}", first):
            value = first
    value = re.sub(r"\b\d{1,2}-\d{1,2}-\d{2,4}\b", "", value).strip(" ,;-")
    value = re.sub(r"\s+", " ", value)
    return value


def _extract_agency(text: str, county: str = "") -> str | None:
    patterns = (
        r"arresting agency\s*[:\-]\s*(.+)",
        r"holding agency/arrest\s*[:\-]\s*(.+)",
        r"agency/arrest\s*[:\-]\s*(.+)",
        r"\bagenc(?:i(?:es)?|y)\s*[:\-]\s*(.+)",
        r"\barrest\s*[:\-]\s*(.+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        value = _clean_agency_capture(match.group(1))
        if not value:
            continue
        upper = value.upper()
        if upper in _AGENCY_ALIASES:
            return _AGENCY_ALIASES[upper]
        if re.fullmatch(r"PD", upper) and len(value) <= 4:
            if county:
                return f"{_title_case_county(county)} Police Department"
            return None  # ambiguous; caller uses the jurisdiction default
        if re.search(r"sheriff|police|department|marshal|deputy|trooper|corps|doc|contract", value, re.IGNORECASE):
            return value
        # Abbreviated agency codes are useful when they are known; otherwise
        # leave resolution to the source config/jurisdiction.
        if len(value) <= 6 and re.fullmatch(r"[A-Z]{2,6}", upper):
            return _AGENCY_ALIASES.get(upper)
    return None


def _agency_from_filename(filename: str | None) -> str | None:
    if not filename:
        return None
    stem = Path(filename).stem if isinstance(filename, str) else str(filename)
    first = re.split(r"[_\-\s]+", stem, maxsplit=1)[0].lower()
    return _CITY_AGENCIES.get(first)


def resolve_agency(
    text: str | None,
    source_config: dict[str, Any] | None = None,
    *,
    county: str = "",
    filename: str | None = None,
) -> AgencyResult:
    """Resolve the originating agency from raw text, source config, or county."""

    source_config = source_config or {}
    explicit = _extract_agency(text or "", county)
    if explicit:
        return AgencyResult(explicit, "raw_text", 0.95)

    configured = source_config.get("agency_name") or source_config.get("agency")
    if configured:
        return AgencyResult(str(configured), "source_config", 0.9)
    facility = source_config.get("facility_name")
    if facility:
        # A jail source config names the custody facility; that is the agency
        # the booking record is attributable to when the roster has no
        # separate arresting-agency field.
        return AgencyResult(str(facility), "source_config", 0.85)

    city = _agency_from_filename(filename)
    if city:
        return AgencyResult(city, "filename_city", 0.8)

    county_name = _county_sheriff(county)
    if county_name and county_name != "Unknown agency":
        return AgencyResult(county_name, "jurisdiction_default", 0.6)

    return AgencyResult("Unknown agency", "unknown", 0.0)


def compute_source_hash(*parts: object) -> str:
    payload = "\x1f".join("" if part is None else str(part) for part in parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _base_update(result: NormalizationResult, agency: AgencyResult, hash_value: str) -> dict[str, Any]:
    return {
        "agency_name": agency.name,
        "agency_source": agency.source,
        "agency_confidence": agency.confidence,
        "mca_section": result.mca_section,
        "mca_statute": result.mca_statute,
        "nibrs_code": result.nibrs_code,
        "nibrs_category": result.nibrs_category,
        "nibrs_against": result.nibrs_against,
        "mtibrs_code": result.mtibrs_code,
        "ncic_codes": result.ncic_codes,
        "normalized_charge": result.normalized_charge,
        "normalization_status": result.status,
        "match_basis": result.match_basis,
        "crosswalk_version": CROSSWALK_VERSION,
        "normalized_at": _now(),
        "normalization_notes": result.notes,
        "source_hash": hash_value,
    }


def normalize_record(
    conn,
    row: dict[str, Any] | object,
    crosswalk: Crosswalk | None = None,
    vocabulary: set[str] | None = None,
) -> tuple[dict[str, Any], NormalizationResult]:
    """Return the column values to write for one ``records`` row."""

    crosswalk = crosswalk or load_crosswalk()
    vocabulary = vocabulary if vocabulary is not None else build_vocabulary(crosswalk)
    row_dict = dict(row) if not isinstance(row, dict) else row
    blotter = None
    if row_dict.get("blotter_id") is not None:
        blotter = conn.execute(
            "SELECT filename, county FROM blotters WHERE id = ?",
            (row_dict["blotter_id"],),
        ).fetchone()
    blotter_dict = dict(blotter) if blotter else {}
    filename = blotter_dict.get("filename") or row_dict.get("blotter_filename")
    county = row_dict.get("county") or blotter_dict.get("county") or ""

    details = str(row_dict.get("details") or "").strip()
    incident = str(row_dict.get("incident") or "").strip()
    incident_type = str(row_dict.get("incident_type") or "").strip()
    # Prefer the narrative; append the incident line only when it adds text
    # the narrative does not already contain.  This keeps normalized_charge
    # from repeating the same CAD line three times.
    parts = [details] if details else []
    if incident and incident.lower() not in details.lower():
        parts.append(incident)
    text = " ".join(parts).strip()
    if not text:
        text = incident_type
    result = normalize_text(text, crosswalk, vocabulary)
    agency = resolve_agency(
        text,
        {"filename": filename, "county": county},
        county=county,
        filename=filename,
    )
    update = _base_update(result, agency, compute_source_hash(text, filename, county, CROSSWALK_VERSION, NORMALIZATION_VERSION))
    return update, result


def normalize_booking(
    conn,
    row: dict[str, Any] | object,
    crosswalk: Crosswalk | None = None,
    vocabulary: set[str] | None = None,
) -> tuple[dict[str, Any], NormalizationResult]:
    """Return the column values to write for one ``jail_bookings`` row."""

    crosswalk = crosswalk or load_crosswalk()
    vocabulary = vocabulary if vocabulary is not None else build_vocabulary(crosswalk)
    row_dict = dict(row) if not isinstance(row, dict) else row
    source_id = row_dict.get("source_id")
    facility = row_dict.get("facility_name") or ""
    county = row_dict.get("county_name") or ""

    source_config: dict[str, Any] = {"facility_name": facility, "county_name": county}
    if source_id is not None:
        source = conn.execute(
            "SELECT facility_name, county_name FROM jail_booking_sources WHERE id = ?",
            (source_id,),
        ).fetchone()
        if source:
            source_dict = dict(source)
            source_config.update(
                {
                    "facility_name": source_dict.get("facility_name") or facility,
                    "county_name": source_dict.get("county_name") or county,
                }
            )

    charges = str(row_dict.get("charges_summary") or "").strip()
    raw_json = str(row_dict.get("raw_json") or "").strip()
    # A stub summary is not a charge; use the detailed summary inside raw_json
    # (or the raw JSON itself) when the summary is just a placeholder.
    if not charges or (charges.startswith("Charge details available") and len(charges) < 300):
        charges = ""
        if raw_json and raw_json not in ("{}", "null"):
            try:
                parsed = json.loads(raw_json)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                charges = str(parsed.get("charges_summary") or "").strip()
            if not charges:
                charges = raw_json
    text = charges
    result = normalize_text(text, crosswalk, vocabulary)
    agency = resolve_agency(text, source_config, county=county)
    update = _base_update(result, agency, compute_source_hash(text, facility, county, CROSSWALK_VERSION, NORMALIZATION_VERSION))
    update["arresting_agency"] = agency.name
    return update, result


def attach_crosswalk_meta(result: NormalizationResult) -> NormalizationResult:
    """Keep result objects useful when callers only have the raw text."""

    meta = load_crosswalk_meta()
    result.notes = (result.notes + " " if result.notes else "") + (
        f"Crosswalk {meta.get('version', CROSSWALK_VERSION)} "
        f"({meta.get('updated', 'unknown')}); {meta.get('rows', 0)} mapped rows."
    )
    return result


__all__ = [
    "CROSSWALK_VERSION",
    "AgencyResult",
    "NormalizationResult",
    "attach_crosswalk_meta",
    "build_vocabulary",
    "load_crosswalk",
    "load_crosswalk_meta",
    "normalize_booking",
    "normalize_record",
    "normalize_text",
    "resolve_agency",
]