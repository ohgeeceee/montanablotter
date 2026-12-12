"""Text handling for MTIBRS/MCA normalization.

The raw strings in this project come from several very different sources:
official PDF blotters, CAD exports, jail rosters, and structured agency
submissions.  This module knows how to find an MCA statute in that text,
clean CAD-style noise, and correct the common typos that show up in CAD
free-text fields.  It deliberately does not know the MCA -> NIBRS mapping;
see :mod:`services.normalization.crosswalk`.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

# MCA sections are NN-NN-NN, optionally followed by subsections such as
# (1)(c) and a bracketed degree such as [2nd].  The negative lookbehind/ahead
# keeps dates (12-11-2026) and dollar amounts from being mistaken for statutes.
MCA_TOKEN_RE = re.compile(
    r"(?<![\d-])"
    r"(\d{1,2}-\d{1,2}-\d{1,4})"
    r"((?:\([^)]*\))*)"
    r"(\s*\[[^\]]*\])?"
    r"(?![\d-])"
)

_STATEMENT_CONTEXT_RE = re.compile(
    r"\b(?:mca|montana code annotated|statute|statute code|code|section)\b",
    re.IGNORECASE,
)

_LEVEL_ALIASES = {
    "1": "1st",
    "1st": "1st",
    "first": "1st",
    "2": "2nd",
    "2nd": "2nd",
    "second": "2nd",
    "3": "3rd",
    "3rd": "3rd",
    "third": "3rd",
    "3rd+": "3rd+",
    "3 or subsequent": "3rd+",
    "agg 1st": "agg 1st",
    "agg 2nd": "agg 2nd",
    "agg 3rd": "agg 3rd",
}


@dataclass(frozen=True)
class Statute:
    """An MCA citation found in raw text.

    ``section`` is the bare ``45-5-206`` style section.  ``subsection`` keeps
    the parenthetical part (``(1)(c)``) and ``level`` keeps the bracketed
    degree (``2nd``) when one is present.
    """

    raw: str
    section: str
    subsection: str
    level: str

    @property
    def full(self) -> str:
        parts = [self.section]
        if self.subsection:
            parts.append(self.subsection)
        if self.level:
            parts.append(f"[{self.level}]")
        return "".join(parts)


def _clean_token(token: str) -> str:
    return token.strip()


def _parse_token(token: str) -> Statute | None:
    token = _clean_token(token)
    if not token:
        return None
    bracket = re.search(r"\[([^\]]*)\]", token, re.IGNORECASE)
    level_raw = bracket.group(1) if bracket else ""
    body = re.sub(r"\s*\[[^\]]*\]", "", token, flags=re.IGNORECASE)
    match = re.match(r"(\d{1,2}-\d{1,2}-\d{1,4})((?:\([^)]*\))*)$", body)
    if not match:
        return None
    section, subsection = match.group(1), match.group(2)
    level = _LEVEL_ALIASES.get(level_raw.strip().lower(), level_raw.strip())
    return Statute(raw=token, section=section, subsection=subsection, level=level)


def _is_date_like(statute: Statute, context: str) -> bool:
    """Reject MM-DD-YYYY tokens unless they are explicitly statute-labelled."""

    match = re.match(r"^(\d{1,2})-(\d{1,2})-(\d{4})$", statute.section)
    if not match:
        return False
    month, day, year = (int(part) for part in match.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31 and 1900 <= year <= 2099):
        return False
    return not _STATEMENT_CONTEXT_RE.search(context)


def extract_statutes(text: str | None) -> list[Statute]:
    """Return MCA citations found in *text*, preferring statute-labelled ones.

    Raw CAD text often contains several numbers that are not MCA sections
    (dates, ages, bond amounts).  The tokenizer above is intentionally narrow;
    this function only returns tokens that look like MCA sections and, when a
    nearby label exists, prefers those.
    """

    if not text:
        return []
    matches = list(MCA_TOKEN_RE.finditer(str(text)))
    if not matches:
        return []

    labelled: list[Statute] = []
    ordinary: list[Statute] = []
    for match in matches:
        token = match.group(0)
        statute = _parse_token(token)
        if statute is None:
            continue
        start = max(0, match.start() - 60)
        context = str(text)[start : match.end() + 20]
        if _is_date_like(statute, context):
            continue
        (labelled if _STATEMENT_CONTEXT_RE.search(context) else ordinary).append(statute)

    chosen = labelled or ordinary
    # De-duplicate while preserving order.
    seen: set[str] = set()
    result: list[Statute] = []
    for statute in chosen:
        key = statute.full.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(statute)
    return result


def extract_statute(text: str | None) -> Statute | None:
    statutes = extract_statutes(text)
    return statutes[0] if statutes else None


def clean_charge_text(text: str | None) -> str:
    """Normalize unicode, whitespace, and invisible characters in raw charges."""

    if not text:
        return ""
    value = str(text)
    # Curly quotes/dashes and zero-width characters are common in PDF/HTML
    # extracts and make otherwise identical charges look different.
    value = (
        value.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2212", "-")
        .replace("\u00a0", " ")
        .replace("\u200b", "")
        .replace("\u00ad", "")
    )
    value = re.sub(r"[ \t\r\f\v]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


# Common CAD misspellings/abbreviations.  These are intentionally conservative:
# expand a known bad token, then let the vocabulary/fuzzy pass handle the rest.
TYPO_MAP = {
    "ASSLT": "ASSAULT",
    "ASLT": "ASSAULT",
    "ASULANT": "ASSAULT",
    "ASSULANT": "ASSAULT",
    "DISORDLY": "DISORDERLY",
    "DISORDERLY CONDUCT": "DISORDERLY CONDUCT",
    "BURGARLY": "BURGLARY",
    "BURGRARY": "BURGLARY",
    "TRESPASS": "TRESPASS",
    "MARIJUANA": "MARIJUANA",
    "WEAPON": "WEAPON",
    "EMBEZZELMENT": "EMBEZZLEMENT",
    "EMBELZMENT": "EMBEZZLEMENT",
    "ROBBERY": "ROBBERY",
    "EXTERSION": "EXTORTION",
    "EXTORTION": "EXTORTION",
    "ARSON": "ARSON",
    "LARCENY": "LARCENY",
    "SHOPLIFTING": "SHOPLIFTING",
    "POCKETPICKING": "POCKET PICKING",
    "PURSE SNATCHING": "PURSE SNATCHING",
    "DRIVING UNDER THE INFLUENCE": "DRIVING UNDER THE INFLUENCE",
    "UNDER THE INFLUENCE": "UNDER THE INFLUENCE",
}

# Words that should never be "corrected" by the fuzzy pass.
_STOP_WORDS = {
    "THE", "AND", "FOR", "WITH", "FROM", "THIS", "THAT", "THESE", "THOSE",
    "HAVING", "BEING", "OTHER", "OTHERWISE", "PERSON", "PEOPLE", "OFFENSE",
    "OFFENCES", "CRIME", "CRIMES", "CITY", "COUNTY", "STATE", "MONTANA",
    "FIRST", "SECOND", "THIRD", "FELONY", "MISDEMEANOR", "CONVICTION",
    "ARREST", "ARRESTED", "BOOKED", "BOOKING", "JAIL", "CUSTODY", "DEPARTMENT",
    "POLICE", "SHERIFF", "SUPERVISOR", "SERGEANT", "DETECTIVE", "OFFICER",
    "PATROL", "CORPS", "CITIZEN", "CONTACT", "REPORT", "INCIDENT", "CALL",
    "DATE", "TIME", "LOCATION", "CASE", "NUMBER", "AGENCY", "HOLDING",
    "JURISDICTIONAL", "WARRANT", "ADDITIONAL", "HOLD", "BAIL", "BOND",
}


def _vocabulary_from_rows(rows: Iterable[object]) -> set[str]:
    words: set[str] = set(_STOP_WORDS)
    for row in rows:
        description = getattr(row, "mca_description", "") or ""
        for token in re.findall(r"[A-Za-z][A-Za-z\-']+", description.upper()):
            if len(token) >= 4:
                words.add(token)
    return words


def correct_typos(text: str, vocabulary: set[str] | None = None) -> str:
    """Expand known CAD typos and lightly fuzzy-fix unseen tokens.

    The fuzzy pass is conservative: it only touches alphabetic tokens of five
    or more characters, ignores common words, and requires a very close match
    (ratio >= 0.90).  That keeps normal charge text intact while turning
    ``DISORDLY`` into ``DISORDERLY``.
    """

    import difflib

    vocab = set(vocabulary or _vocabulary_from_rows([]))
    # Always include the explicit typo map keys/targets.
    for wrong, right in TYPO_MAP.items():
        vocab.add(wrong)
        vocab.add(right)

    def fix_token(match: re.Match[str]) -> str:
        token = match.group(0)
        upper = token.upper()
        if upper in TYPO_MAP:
            return TYPO_MAP[upper]
        if not re.fullmatch(r"[A-Za-z][A-Za-z\-']+", token):
            return token
        if len(token) < 5 or upper in _STOP_WORDS or upper in vocab:
            return token
        # Avoid correcting versions/IDs and tokens that are already close to a
        # stop word or common abbreviation.
        if any(ch.isdigit() for ch in token):
            return token
        candidates = [word for word in vocab if len(word) == len(upper)]
        if not candidates:
            candidates = list(vocab)
        best = difflib.get_close_matches(upper, candidates, n=1, cutoff=0.90)
        if not best:
            return token
        # Only apply when the edit distance is small; ratio alone can match a
        # short token to a long vocabulary word.
        if difflib.SequenceMatcher(None, upper, best[0]).ratio() < 0.90:
            return token
        return best[0]

    return re.sub(r"[A-Za-z][A-Za-z\-']+", fix_token, text)


# Ordered keyword rules for raw CAD/blotter text that has no MCA section.
# Each rule tries a section first, then a NIBRS code.  Rule order matters:
# aggravated/weapon contexts must be checked before generic assault.
KEYWORD_RULES: list[dict[str, object]] = [
    {
        "name": "dui",
        "patterns": [r"\bDUI\b", r"\bDWI\b", r"DRIVING UNDER THE INFLUENCE", r"UNDER THE INFLUENCE"],
        "section": "61-8-1002",
        "nibrs": "90D",
        "priority": 100,
    },
    {
        "name": "aggravated_assault_weapon",
        "patterns": [r"AGGRAVATED ASSAULT", r"ASSAULT.*WEAPON", r"ASSAULT.*DEADLY WEAPON", r"ASSAULT.*BITE"],
        "section": "45-5-202",
        "nibrs": "13A",
        "priority": 95,
    },
    {
        "name": "intimidation",
        "patterns": [r"INTIMIDATION", r"REASONABLE APREHENSION", r"ASSAULT.*APPREHENSION"],
        "section": "45-5-201-D",
        "nibrs": "13C",
        "priority": 92,
    },
    {
        "name": "simple_assault",
        "patterns": [r"\bASSAULT\b", r"\bASSLT\b", r"\bASLT\b", r"BATTERY"],
        "section": "45-5-201",
        "nibrs": "13B",
        "priority": 90,
    },
    {
        "name": "family_assault",
        "patterns": [r"PARTNER.*FAMILY", r"FAMILY.*ASSAULT", r"DOMESTIC.*ASSAULT", r"INTIMATE PARTNER"],
        "section": "45-5-206",
        "nibrs": "13B",
        "priority": 91,
    },
    {
        "name": "robbery",
        "patterns": [r"\bROBBERY\b"],
        "section": "45-5-401",
        "nibrs": "120",
        "priority": 95,
    },
    {
        "name": "burglary",
        "patterns": [r"\bBURGLARY\b"],
        "section": "45-6-204",
        "nibrs": "220",
        "priority": 90,
    },
    {
        "name": "trespass",
        "patterns": [r"\bTRESPASS\b", r"CRIMINAL TRESPASS"],
        "section": "45-6-203",
        "nibrs": "90J",
        "priority": 85,
    },
    {
        "name": "theft_subtypes",
        "patterns": [
            r"SHOPLIFT", r"POCKET.?PICK", r"PURSE.?SNATCH", r"EMBEZZL",
            r"STOLEN PROPERTY", r"RECEIVING STOLEN", r"MOTOR VEHICLE THEFT",
            r"ALL OTHER LARCENY", r"\bLARCENY\b", r"\bTHEFT\b",
        ],
        "section": "45-6-301",
        "nibrs": "23H",
        "priority": 88,
        "subtypes": {
            "SHOPLIFT": ("23C", "45-6-301-F"),
            "POCKET": ("23A", "45-6-301-A"),
            "PURSE": ("23B", "45-6-301-B"),
            "EMBEZZL": ("270", "45-6-301"),
            "STOLEN PROPERTY": ("280", "45-6-314"),
            "RECEIVING STOLEN": ("280", "45-6-314"),
            "MOTOR VEHICLE THEFT": ("240", "45-6-301-C"),
        },
    },
    {
        "name": "disorderly",
        "patterns": [r"DISORDERLY", r"FAILURE OF DISORDERLY PERSONS TO DISPERSE"],
        "section": "45-8-101",
        "nibrs": "90C",
        "priority": 80,
    },
    {
        "name": "drugs",
        "patterns": [
            r"\bMARIJUANA\b", r"\bCOCAINE\b", r"\bMETHAMPHETAMINE\b", r"\bFENTANYL\b",
            r"\bHEROIN\b", r"\bDRUG\b", r"\bDRUGS\b", r"\bCONTROLLED SUBSTANCE\b",
            r"\bPOSESSION.*DRUG", r"DISTRIBUT.*DRUG",
        ],
        "section": "45-9-101",
        "nibrs": "35A",
        "priority": 85,
    },
    {
        "name": "sexual_assault",
        "patterns": [r"SEXUAL ASSAULT", r"SEXUAL ABUSE", r"FORCIBLE RAPE", r"SODOMY"],
        "section": "45-5-502",
        "nibrs": "11D",
        "priority": 95,
    },
    {
        "name": "kidnapping",
        "patterns": [r"\bKIDNAPPING\b", r"\bABUCTION\b", r"UNLAWFUL IMPRISONMENT"],
        "section": "45-5-205",
        "nibrs": "11A",
        "priority": 95,
    },
    {
        "name": "arson",
        "patterns": [r"\bARSON\b"],
        "section": "45-6-207",
        "nibrs": "200",
        "priority": 90,
    },
    {
        "name": "extortion",
        "patterns": [r"\bEXTORTION\b", r"\BBLACKMAIL\b"],
        "section": "45-5-209",
        "nibrs": "210",
        "priority": 90,
    },
    {
        "name": "embezzlement",
        "patterns": [r"\bEMBEZZL"],
        "section": "45-6-301",
        "nibrs": "270",
        "priority": 90,
    },
    {
        "name": "stolen_property",
        "patterns": [r"STOLEN PROPERTY", r"RECEIVING STOLEN", r"DISPOSAL OF STOLEN"],
        "section": "45-6-314",
        "nibrs": "280",
        "priority": 90,
    },
    {
        "name": "motor_vehicle_theft",
        "patterns": [r"MOTOR VEHICLE THEFT", r"UNAUTHORIZED USE OF A MOTOR VEHICLE"],
        "section": "45-6-301",
        "nibrs": "240",
        "priority": 90,
    },
    {
        "name": "fraud",
        "patterns": [r"\bFRAUD\b", r"\bFALSE PRETENSE\b", r"IDENTITY THEFT", r"CREDIT CARD"],
        "section": "45-8-201",
        "nibrs": "26A",
        "priority": 85,
    },
    {
        "name": "criminal_endangerment",
        "patterns": [r"CRIMINAL ENDANGERMENT", r"CHILD ENDANGERMENT"],
        "section": "45-5-207",
        "nibrs": "90Z",
        "priority": 85,
    },
    {
        "name": "privacy_communications",
        "patterns": [r"PRIVACY IN COMMUNICATIONS", r"RECORD.*CONVERSATION", r"HIDDEN DEVICE"],
        "section": "45-8-213",
        "nibrs": "90Z",
        "priority": 85,
    },
    {
        "name": "obscenity",
        "patterns": [r"\bOBSCENITY\b", r"\bPORNOGRAPHY\b", r"OBSCENE MATERIAL"],
        "section": "45-8-201",
        "nibrs": "520",
        "priority": 90,
    },
    {
        "name": "prostitution",
        "patterns": [r"\bPROSTITUTION\b", r"\bSEX WORK\b"],
        "section": "45-5-625",
        "nibrs": "370",
        "priority": 90,
    },
    {
        "name": "gambling",
        "patterns": [r"\bGAMBLING\b", r"ILLEGAL GAMING"],
        "section": "23-5-153",
        "nibrs": "39C",
        "priority": 85,
    },
    {
        "name": "loitering",
        "patterns": [r"\bLOITERING\b", r"\bCURFEW\b"],
        "section": "45-8-105",
        "nibrs": "720",
        "priority": 80,
    },
    {
        "name": "homicide",
        "patterns": [r"\bMURDER\b", r"\bHOMICIDE\b"],
        "section": "45-5-101",
        "nibrs": "09A",
        "priority": 98,
    },
    {
        "name": "negligent_manslaughter",
        "patterns": [r"NEGLIGENT MANSLAUGHTER", r"MANSLAUGHTER"],
        "section": "45-5-102",
        "nibrs": "09B",
        "priority": 97,
    },
]


def _compile_rules() -> list[dict[str, object]]:
    compiled = []
    for rule in KEYWORD_RULES:
        item = dict(rule)
        item["regex"] = re.compile("|".join(rule["patterns"]), re.IGNORECASE)
        compiled.append(item)
    compiled.sort(key=lambda item: int(item.get("priority", 0)), reverse=True)
    return compiled


_COMPILED_KEYWORD_RULES = _compile_rules()


def keyword_rule_for(text: str) -> dict[str, object] | None:
    """Return the highest-priority keyword rule matching *text*."""

    normalized = clean_charge_text(text).upper()
    for rule in _COMPILED_KEYWORD_RULES:
        if rule["regex"].search(normalized):  # type: ignore[arg-type]
            return rule
    return None


def token_terms(text: str) -> set[str]:
    return {token for token in re.findall(r"[A-Z][A-Z0-9\-']+", clean_charge_text(text).upper()) if len(token) >= 4}


def phrase_terms(text: str) -> list[str]:
    normalized = clean_charge_text(text).upper()
    phrases = [
        "DRIVING UNDER THE INFLUENCE", "UNDER THE INFLUENCE", "SIMPLE ASSAULT",
        "AGGRAVATED ASSAULT", "PARTNER OR FAMILY", "DOMESTIC ASSAULT",
        "ALL OTHER LARCENY", "STOLEN PROPERTY", "RECEIVING STOLEN",
        "MOTOR VEHICLE THEFT", "DISORDERLY CONDUCT", "CRIMINAL ENDANGERMENT",
        "SEXUAL ASSAULT", "UNLAWFUL IMPRISONMENT", "POCKET PICKING",
        "PURSE SNATCHING", "SHOPLIFTING", "EMBEZZLEMENT", "EXTORTION",
        "BLACKMAIL", "ARSON", "TRESPASS", "BURGLARY", "ROBBERY",
        "PROSTITUTION", "GAMBLING", "LOITERING", "CURFEW", "KIDNAPPING",
        "UNLAWFUL IMPRISONMENT", "NEGLIGENT MANSLAUGHTER", "MANSLAUGHTER",
        "MURDER", "HOMICIDE", "IDENTITY THEFT", "CREDIT CARD", "WIRE FRAUD",
        "WELFARE FRAUD", "IMPERSONATION", "DRUG EQUIPMENT", "NARCOTIC",
    ]
    return [phrase for phrase in phrases if phrase in normalized]