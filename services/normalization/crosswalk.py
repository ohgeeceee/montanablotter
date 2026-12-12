"""MCA -> NIBRS crosswalk loader and matcher.

The data file is generated from the MBCC v2026.2 MTIBRS MCA Bond Book to
NIBRS Crosswalk (updated 2026-10-16).  It contains the 621 Full Bond Schedule
rows that carry a NIBRS offense code.  Column R is the MCA statute the MTIBRS
repository accepts, column T is the NIBRS offense code, column U is the
MTIBRS code, column V is NCIC, and column W is Crime Against.

Matching is deliberately hierarchical: an explicit subsection/degree wins, a
bare section falls back to the section's default NIBRS code, and keyword
inference is only used when the raw text contains no MCA citation at all.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .text import Statute, extract_statutes, keyword_rule_for, phrase_terms, token_terms

DATA_DIR = Path(__file__).parent / "data"
CROSSWALK_FILE = DATA_DIR / "mtibrs_crosswalk.json"
CODES_FILE = DATA_DIR / "nibrs_codes.json"


def _clean(value: object) -> str:
    return "" if value is None else str(value).strip()


def _norm_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _norm_subsection(value: str) -> str:
    return re.sub(r"\s+", "", value or "").lower()


def _norm_level(value: str) -> str:
    value = (value or "").strip().lower()
    aliases = {
        "1": "1st", "first": "1st",
        "2": "2nd", "second": "2nd",
        "3": "3rd", "third": "3rd", "3rd+": "3rd+",
        "3 or subsequent": "3rd+",
        "agg 1st": "agg 1st", "agg 2nd": "agg 2nd", "agg 3rd": "agg 3rd",
    }
    return aliases.get(value, value)


def _section_variants(section: str) -> list[str]:
    """Yield the section and zero-padded MCA variants for fuzzy section matching."""

    section = (section or "").strip()
    if not section:
        return []
    variants = [section]
    match = re.match(r"^(\d{1,2})-(\d{1,2})-(\d{1,4})(.*)$", section)
    if not match:
        return variants
    first, second, third, tail = match.groups()
    for length in (3, 4):
        if len(third) < length:
            padded = f"{first}-{second}-{third.zfill(length)}{tail}"
            if padded not in variants:
                variants.append(padded)
    return variants


@dataclass(frozen=True)
class CrosswalkRow:
    row: int
    mca_code: str
    mca_description: str
    degree: str
    penalty_section: str
    nibrs_mca: str
    nibrs_modifier: str
    nibrs_code: str
    mtibrs_code: str
    ncic_codes: str
    crime_against: str
    action: str
    last_amended: str

    @property
    def section(self) -> str:
        match = re.match(r"(\d{1,2}-\d{1,2}-\d{1,4})", self.mca_code)
        return match.group(1) if match else ""

    @property
    def subsection(self) -> str:
        match = re.match(r"^\d{1,2}-\d{1,2}-\d{1,4}((?:\([^)]*\))*)(?:\s*\[[^\]]*\])?$", self.mca_code)
        return match.group(1) if match else ""

    @property
    def level(self) -> str:
        match = re.search(r"\[([^\]]*)\]", self.mca_code, re.IGNORECASE)
        return _norm_level(match.group(1)) if match else ""


@dataclass(frozen=True)
class LookupResult:
    row: CrosswalkRow | None
    basis: str
    confidence: float
    note: str = ""


class Crosswalk:
    def __init__(self, rows: list[CrosswalkRow], codes: dict[str, dict[str, str]]):
        self.rows = rows
        self.codes = codes
        self._exact: dict[tuple[str, str, str], CrosswalkRow] = {}
        self._by_section: dict[str, list[CrosswalkRow]] = {}
        self._by_subsection: dict[tuple[str, str], list[CrosswalkRow]] = {}
        self._by_level: dict[tuple[str, str], list[CrosswalkRow]] = {}
        self._by_nibrs: dict[str, list[CrosswalkRow]] = {}
        self._by_statute: dict[str, CrosswalkRow] = {}
        self._term_index: dict[str, list[int]] = {}

        for index, row in enumerate(rows):
            statute = _row_statute(row)
            key = (statute.section, _norm_subsection(statute.subsection), _norm_level(statute.level))
            self._exact[key] = row
            self._by_section.setdefault(statute.section, []).append(row)
            if statute.subsection:
                self._by_subsection.setdefault((statute.section, _norm_subsection(statute.subsection)), []).append(row)
            if statute.level:
                self._by_level.setdefault((statute.section, _norm_level(statute.level)), []).append(row)
            self._by_nibrs.setdefault(row.nibrs_code, []).append(row)
            if row.nibrs_mca:
                self._by_statute[_norm_space(row.nibrs_mca).lower()] = row
            for term in _row_terms(row):
                self._term_index.setdefault(term, []).append(index)

        # Default NIBRS code for bare sections.  These are the "all other" /
        # least-specialized rows when a source only cites the section.
        self._section_default_nibrs = {
            "45-5-201": "13B",
            "45-5-206": "13B",
            "45-6-204": "220",
            "45-6-301": "23H",
            "45-9-101": "35A",
            "45-8-201": "520",
            "45-5-502": "11D",
            "45-5-207": "90Z",
            "45-8-213": "90Z",
        }

    # -- lookup -----------------------------------------------------------
    @staticmethod
    def _row_score(row: CrosswalkRow, hint: str) -> int:
        text = (hint or "").upper()
        description = (row.mca_description or "").upper()
        score = 0
        for phrase in phrase_terms(text):
            if phrase in description:
                score += 5
        for token in token_terms(text):
            if token in description:
                score += 1
        return score

    def _choose(
        self,
        rows: list[CrosswalkRow],
        hint: str,
        default_nibrs: str | None = None,
        preferred_section: str | None = None,
    ) -> CrosswalkRow | None:
        if not rows:
            return None
        if len(rows) == 1:
            return rows[0]
        if hint:
            scored = sorted(
                ((self._row_score(row, hint), row) for row in rows),
                key=lambda item: item[0],
                reverse=True,
            )
            top_score = scored[0][0]
            if top_score > 0:
                # Several levels of the same offense can tie; the first is a
                # fair default, but an explicitly preferred section wins.
                top_rows = [row for score, row in scored if score == top_score]
                if preferred_section:
                    for row in top_rows:
                        if row.section == preferred_section:
                            return row
                else:
                    # Do not invent an aggravated degree when the source text
                    # does not say "aggravated".
                    if "AGG" not in hint.upper():
                        for row in top_rows:
                            if not row.level.startswith("agg"):
                                return row
                    return top_rows[0]
        if default_nibrs:
            for row in rows:
                if row.nibrs_code == default_nibrs:
                    return row
        return rows[0]

    def _prefix_rows(self, section: str) -> list[CrosswalkRow]:
        parts = (section or "").split("-")
        if len(parts) != 3 or len(parts[2]) >= 3:
            return []
        prefix = "-".join(parts)
        return [row for row in self.rows if row.section.startswith(prefix)]

    def lookup_statute(self, statute: Statute, hint: str = "") -> LookupResult:
        section = statute.section
        subsection = _norm_subsection(statute.subsection)
        level = _norm_level(statute.level)

        # 1. Exact section + subsection + level.
        row = self._exact.get((section, subsection, level))
        if row:
            return LookupResult(row, "explicit_statute", 1.0)

        # 2. Exact section + subsection, any level.
        if subsection:
            rows = self._by_subsection.get((section, subsection), [])
            if rows:
                return LookupResult(self._choose(rows, hint), "subsection", 0.92)

        # 3. Exact section + level, any subsection.
        if level:
            rows = self._by_level.get((section, level), [])
            if rows:
                return LookupResult(self._choose(rows, hint), "degree", 0.9)

        # 4. Bare section, with zero-padded variants for older citations.
        for variant in _section_variants(section):
            rows = self._by_section.get(variant, [])
            if not rows:
                continue
            return LookupResult(
                self._choose(rows, hint, self._section_default_nibrs.get(variant)),
                "section",
                0.85,
            )

        # 5. Older short section numbers (45-6-2 for 45-6-203) and the
        # accepted statute form (column R).
        prefix_rows = self._prefix_rows(section)
        if prefix_rows:
            preferred = None
            if section == "45-6-2":
                preferred = "45-6-204" if "BURGLAR" in hint.upper() and "TRESPASS" not in hint.upper() else "45-6-203"
            return LookupResult(
                self._choose(
                    prefix_rows,
                    hint,
                    self._section_default_nibrs.get(section),
                    preferred_section=preferred,
                ),
                "section_prefix",
                0.75,
            )
        if statute.full:
            row = self._by_statute.get(_norm_space(statute.full).lower())
            if row:
                return LookupResult(row, "accepted_statute", 0.95)
        return LookupResult(None, "mca_not_in_crosswalk", 0.0, "MCA section is not in the v2026.2 crosswalk")

    def lookup_by_nibrs(self, code: str) -> CrosswalkRow | None:
        rows = self._by_nibrs.get((code or "").strip().upper())
        return rows[0] if rows else None

    def lookup_by_section(self, section: str) -> CrosswalkRow | None:
        for variant in _section_variants(section):
            rows = self._by_section.get(variant, [])
            if not rows:
                continue
            preferred = self._section_default_nibrs.get(variant)
            if preferred:
                for candidate in rows:
                    if candidate.nibrs_code == preferred:
                        return candidate
            return rows[0]
        return None

    def lookup_by_statute(self, statute: str) -> CrosswalkRow | None:
        return self._by_statute.get(_norm_space(statute).lower())

    def nibrs_name(self, code: str) -> tuple[str, str]:
        entry = self.codes.get((code or "").strip().upper())
        if entry:
            return entry.get("name", f"NIBRS {code}"), entry.get("crime_against", "")
        return f"NIBRS {code}", ""

    # -- keyword inference ------------------------------------------------
    def infer_keyword(self, text: str) -> tuple[CrosswalkRow, str, float] | None:
        rule = keyword_rule_for(text)
        if rule:
            subtypes = rule.get("subtypes") or {}
            matched_subtype = None
            upper = text.upper()
            for key, value in subtypes.items():
                if key.lower() in upper:
                    matched_subtype = value
                    break
            if matched_subtype:
                nibrs, section = matched_subtype
                row = self.lookup_by_nibrs(nibrs)
                if row is None and section:
                    row = self.lookup_by_section(section)
                if row:
                    return row, "keyword_rule", 0.9
            section = str(rule.get("section") or "")
            nibrs = str(rule.get("nibrs") or "")
            row = self.lookup_by_section(section) if section else None
            if row is None and nibrs:
                row = self.lookup_by_nibrs(nibrs)
            if row:
                return row, "keyword_rule", 0.9

        # Fallback: score descriptions by shared terms/phrases.
        phrases = set(phrase_terms(text))
        tokens = token_terms(text)
        best_score = 0
        best_rows: list[int] = []
        for phrase in phrases:
            for index in self._term_index.get(phrase.lower(), []):
                if index not in best_rows:
                    best_rows.append(index)
        for token in tokens:
            for index in self._term_index.get(token.lower(), []):
                if index not in best_rows:
                    best_rows.append(index)
        if not best_rows:
            return None
        scored: list[tuple[int, int]] = []
        for index in best_rows:
            row = self.rows[index]
            score = 0
            if any(phrase in (row.mca_description or "").upper() for phrase in phrases):
                score += 3
            for token in tokens:
                if token in (row.mca_description or "").upper():
                    score += 1
            scored.append((score, index))
        scored.sort(reverse=True)
        if not scored or scored[0][0] < 3:
            return None
        # Require a clear winner over the second candidate.
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            return None
        return self.rows[scored[0][1]], "keyword_description", 0.6


def _row_statute(row: CrosswalkRow) -> Statute:
    statutes = extract_statutes(row.mca_code)
    if statutes:
        return statutes[0]
    return Statute(raw=row.mca_code, section=row.section, subsection=row.subsection, level=row.level)


def _row_terms(row: CrosswalkRow) -> set[str]:
    terms: set[str] = set()
    text = f"{row.mca_description} {row.mca_code}"
    for token in re.findall(r"[A-Za-z][A-Za-z\-']+", text.upper()):
        if len(token) >= 4:
            terms.add(token)
    # Multiword phrases that CAD text tends to use.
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
            terms.add(phrase.lower())
    return terms


def load_crosswalk() -> Crosswalk:
    with CROSSWALK_FILE.open() as handle:
        payload = json.load(handle)
    rows = [
        CrosswalkRow(
            row=int(item.get("row", 0)),
            mca_code=_clean(item.get("mca_code")),
            mca_description=_clean(item.get("mca_description")),
            degree=_clean(item.get("degree")),
            penalty_section=_clean(item.get("penalty_section")),
            nibrs_mca=_clean(item.get("nibrs_mca")),
            nibrs_modifier=_clean(item.get("nibrs_modifier")),
            nibrs_code=_clean(item.get("nibrs_code")).upper(),
            mtibrs_code=_clean(item.get("mtibrs_code")),
            ncic_codes=_clean(item.get("ncic_codes")),
            crime_against=_clean(item.get("crime_against")),
            action=_clean(item.get("action")),
            last_amended=_clean(item.get("last_amended")),
        )
        for item in payload.get("rows", [])
    ]
    with CODES_FILE.open() as handle:
        codes_payload = json.load(handle)
    codes = {item["code"].upper(): item for item in codes_payload.get("codes", [])}
    return Crosswalk(rows, codes)


def load_crosswalk_meta() -> dict:
    with CROSSWALK_FILE.open() as handle:
        return json.load(handle).get("meta", {})