"""Coordinate-aware parser for Roosevelt County CURRENT-INMATES-CHARGES PDFs.

The county publishes a fixed-layout roster with one mugshot per inmate.  The
PDF has no ruling lines or table borders, so ``pdfplumber.extract_tables()''
returns nothing.  This module uses the mugshot images as row anchors and word
x-coordinates as column anchors, which recovers every column (booking
date/time, name, age, charges, city/state/ZIP, release date) without relying
on text-extraction order.

Layout assumptions (verified against 2025-11 through 2026-11 rosters):
  * mugshot images are ~54-89pt wide, 84pt tall, near x=247;
  * booking date/time starts at x~55;
  * name starts at x~145;
  * age is a narrow right-aligned value near x=336-345;
  * charges start at x~367;
  * city/state/ZIP starts at x~511;
  * release date starts at x~625 (usually empty in current publishes).

If a page has no mugshot images, the parser falls back to booking-date tokens
as row anchors.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Union

import pdfplumber

BytesLike = Union[bytes, bytearray]

# (cell name, x0 exclusive, x1 exclusive)
DEFAULT_COLUMNS: tuple[tuple[str, float, float], ...] = (
    ("booking", 0.0, 135.0),
    ("name", 135.0, 315.0),
    ("age", 315.0, 360.0),
    ("charges", 360.0, 505.0),
    ("city", 505.0, 615.0),
    ("release", 615.0, 10_000.0),
)

# Mugshot image geometry: x0 range, width range, height range.
IMAGE_X_RANGE = (200.0, 320.0)
IMAGE_WIDTH_RANGE = (40.0, 120.0)
IMAGE_HEIGHT_RANGE = (60.0, 120.0)

DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{2}$")
BOOKING_RE = re.compile(r"^\d{2}/\d{2}/\d{2}")
TOTAL_RECORDS_RE = re.compile(r"Total\s+Records:\s*(\d+)", re.IGNORECASE)

# OCR word boxes can pick up mugshot-border artefacts in the wide name
# column, so narrow the name band to the text left of the mugshot (x<247).
OCR_COLUMNS = (
    ("booking", 0.0, 135.0),
    ("name", 135.0, 245.0),
    ("age", 315.0, 360.0),
    ("charges", 360.0, 505.0),
    ("city", 505.0, 615.0),
    ("release", 615.0, 10_000.0),
)


@dataclass(frozen=True)
class RosterRow:
    """One parsed inmate record, in source-order."""

    booking_raw: str
    person_name: str
    age: int | None
    charges: str
    city: str
    release_raw: str

    @property
    def booking_at(self) -> str | None:
        return _parse_booking_datetime(self.booking_raw)

    @property
    def release_at(self) -> str | None:
        return _parse_date(self.release_raw)


@dataclass
class RosterParseResult:
    rows: list[RosterRow]
    claimed_total: int | None
    page_count: int
    warnings: list[str] = field(default_factory=list)

    @property
    def parsed_total(self) -> int:
        return len(self.rows)

    @property
    def complete(self) -> bool:
        if not self.claimed_total:
            return self.parsed_total > 0
        return self.parsed_total >= self.claimed_total * 0.9


def _space(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _cell_text(words: Iterable[dict]) -> str:
    ordered = sorted(words, key=lambda w: (round(float(w["top"]), 1), float(w["x0"])))
    return _space(" ".join(str(w["text"]) for w in ordered))


def _image_rows(page) -> list[dict]:
    """Return mugshot images sorted by top, excluding banners/decorative images."""
    lo_x, hi_x = IMAGE_X_RANGE
    lo_w, hi_w = IMAGE_WIDTH_RANGE
    lo_h, hi_h = IMAGE_HEIGHT_RANGE
    images = []
    for image in page.images:
        if not (lo_x <= float(image.get("x0", 0)) <= hi_x):
            continue
        if not (lo_w <= float(image.get("width", 0)) <= hi_w):
            continue
        if not (lo_h <= float(image.get("height", 0)) <= hi_h):
            continue
        images.append(image)
    return sorted(images, key=lambda im: float(im["top"]))


def _date_token_rows(page) -> list[tuple[float, float]]:
    """Fallback row bands using MM/DD/YY tokens in the booking column."""
    words = [
        w for w in page.extract_words()
        if w["x1"] < 780 and float(w["top"]) < float(page.height) - 40
    ]
    tokens = [
        w for w in words
        if w["x0"] < 135 and DATE_RE.match(str(w["text"]))
    ]
    tokens.sort(key=lambda w: float(w["top"]))
    bands: list[tuple[float, float]] = []
    for index, token in enumerate(tokens):
        top = float(token["top"]) - 2
        bottom = float(tokens[index + 1]["top"]) - 2 if index + 1 < len(tokens) else float(page.height) - 40
        bands.append((top, bottom))
    return bands


def _summary_bottom(page, words: list[dict]) -> float | None:
    """Return the y of a trailing 'Total Records: N' line, if present."""
    for index, word in enumerate(words):
        if str(word["text"]).strip().lower() != "total":
            continue
        nearby = " ".join(str(w["text"]) for w in words[index:index + 6])
        if "records" in nearby.lower():
            return float(word["top"]) - 2
    return None


def _assign_cells(words: Iterable[dict], columns=DEFAULT_COLUMNS) -> dict[str, list[dict]]:
    cells: dict[str, list[dict]] = {name: [] for name, _, _ in columns}
    for word in words:
        x0 = float(word["x0"])
        for name, left, right in columns:
            if left <= x0 < right:
                cells[name].append(word)
                break
    return cells


def _parse_rows(page, columns=DEFAULT_COLUMNS) -> list[dict[str, str]]:
    words = [
        w for w in page.extract_words()
        if float(w["x1"]) < 780 and float(w["top"]) < float(page.height) - 40
    ]
    summary_bottom = _summary_bottom(page, words)
    if summary_bottom is not None:
        words = [w for w in words if float(w["top"]) < summary_bottom]

    images = _image_rows(page)
    if images:
        bands: list[tuple[float, float]] = []
        for index, image in enumerate(images):
            top = float(image["top"]) - 2
            if index + 1 < len(images):
                bottom = float(images[index + 1]["top"]) - 2
            else:
                # The last row ends with the mugshot; the summary line (if any)
                # sits below it and is excluded above.
                bottom = float(image["bottom"]) + 6
            bands.append((top, bottom))
    else:
        bands = _date_token_rows(page)

    rows: list[dict[str, str]] = []
    for top, bottom in bands:
        row_words = [w for w in words if top - 1 <= float(w["top"]) <= bottom + 1]
        cells = _assign_cells(row_words, columns)
        record = {name: _cell_text(items) for name, items in cells.items()}
        if not BOOKING_RE.match(record.get("booking", "")):
            continue
        rows.append(record)
    return rows


def _parse_booking_datetime(value: str) -> str | None:
    value = _space(value)
    if not value:
        return None
    for fmt in ("%m/%d/%y %H:%M", "%m/%d/%Y %H:%M", "%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


def _parse_date(value: str) -> str | None:
    value = _space(value)
    if not value:
        return None
    for fmt in ("%m/%d/%y %H:%M", "%m/%d/%Y %H:%M", "%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


def _parse_age(value: str) -> int | None:
    value = _space(value)
    if not value:
        return None
    match = re.match(r"^(\d{1,3})(?:\D.*)?$", value)
    if not match:
        return None
    age = int(match.group(1))
    return age if 0 < age < 130 else None


def _tidy_name_part(part: str) -> str:
    part = _space(part)
    if not part:
        return ""
    # OCR often attaches a table artefact ("MARIA =") to the final token.
    part = re.sub(r"^[\s=\|]+|[\s=\|]+$", "", part)
    # The PDF sometimes renders "LAST- FIRST" across a line break.
    part = re.sub(r"\s*-\s*", "-", part)
    part = part.title()
    # Normalise suffixes without the periods PDF text often carries.
    part = re.sub(r"\b(Jr|Sr|II|III|IV)\.?$", lambda m: m.group(1), part, flags=re.IGNORECASE)
    return part


def _person_name(value: str) -> str:
    raw = _space(value)
    if not raw:
        return ""
    if "," in raw:
        last, first = raw.split(",", 1)
    else:
        # Fallback for a missing comma: use the final token as the surname.
        pieces = raw.split()
        if len(pieces) < 2:
            return _tidy_name_part(raw)
        last, first = " ".join(pieces[:-1]), pieces[-1]
    last = _tidy_name_part(last)
    first = _tidy_name_part(first)
    if not last:
        return first
    if not first:
        return last
    return f"{last}, {first}"


class _WordPage:
    """Minimal pdfplumber-like page adapter for OCR word boxes."""

    def __init__(self, words: list[dict], width: float, height: float):
        self._words = words
        self.width = width
        self.height = height
        self.images: list[dict] = []

    def extract_words(self):
        return self._words


def _ocr_pages(source: BytesLike | str) -> tuple[list[_WordPage], str]:
    """OCR a PDF and return word boxes in PDF points plus the extracted text.

    Used only when the text layer yields no roster rows (scanned/image-only
    PDFs).  Tesseract TSV boxes are scaled from render DPI to PDF points, so
    the same coordinate parser can consume them; rows fall back to booking-date
    tokens because OCR has no reliable image anchors.
    """

    import pdf2image
    import pytesseract
    from pytesseract import Output

    pdf_bytes = bytes(source) if isinstance(source, (bytes, bytearray)) else open(source, "rb").read()
    images = pdf2image.convert_from_bytes(pdf_bytes, dpi=300)
    pages: list[_WordPage] = []
    text_parts: list[str] = []

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for image, page in zip(images, pdf.pages):
            data = pytesseract.image_to_data(
                image, config="--psm 6", output_type=Output.DICT
            )
            scale_x = float(page.width) / max(1, image.width)
            scale_y = float(page.height) / max(1, image.height)
            words: list[dict] = []
            for index, text in enumerate(data.get("text", [])):
                text = (text or "").strip()
                if not text:
                    continue
                try:
                    confidence = float(data.get("conf", ["-1"])[index])
                except (TypeError, ValueError):
                    confidence = -1.0
                if confidence < 30:
                    continue
                left = float(data["left"][index])
                top = float(data["top"][index])
                width = float(data["width"][index])
                height = float(data["height"][index])
                words.append(
                    {
                        "text": text,
                        "x0": left * scale_x,
                        "top": top * scale_y,
                        "x1": (left + width) * scale_x,
                        "bottom": (top + height) * scale_y,
                    }
                )
            pages.append(_WordPage(words, float(page.width), float(page.height)))
            text_parts.append(
                pytesseract.image_to_string(image, config="--psm 6")
            )

    return pages, "\n".join(text_parts)


def _claimed_total(text: str) -> int | None:
    match = TOTAL_RECORDS_RE.search(text or "")
    return int(match.group(1)) if match else None


def _read_text_layer(source: BytesLike | str) -> tuple[list[dict[str, str]], list[str], int]:
    if isinstance(source, (bytes, bytearray)):
        pdf = pdfplumber.open(io.BytesIO(bytes(source)))
    else:
        pdf = pdfplumber.open(source)

    rows: list[dict[str, str]] = []
    text_parts: list[str] = []
    page_count = 0
    try:
        for page in pdf.pages:
            page_count += 1
            rows.extend(_parse_rows(page))
            text_parts.append(page.extract_text() or "")
    finally:
        pdf.close()
    return rows, text_parts, page_count


def parse_roster_pdf(source: BytesLike | str) -> RosterParseResult:
    """Parse a Roosevelt County roster PDF (path or in-memory bytes)."""

    warnings: list[str] = []
    rows, all_text_parts, page_count = _read_text_layer(source)
    all_text = "\n".join(all_text_parts)
    claimed_total = _claimed_total(all_text)

    # If the text layer is missing or clearly incomplete (layout drift, a
    # partial text layer), OCR the rendered pages and retry.  The same
    # coordinate parser consumes Tesseract word boxes.
    if not rows or (claimed_total is not None and len(rows) < claimed_total * 0.8):
        ocr_pages, ocr_text = _ocr_pages(source)
        ocr_rows: list[dict[str, str]] = []
        for page in ocr_pages:
            ocr_rows.extend(_parse_rows(page, columns=OCR_COLUMNS))
        if len(ocr_rows) > len(rows):
            rows = ocr_rows
            all_text_parts = [ocr_text]
            page_count = len(ocr_pages)
            all_text = ocr_text
            claimed_total = _claimed_total(all_text)
            warnings.append("text layer yielded too few rows; used OCR fallback")
        elif not rows:
            warnings.append("text layer produced no rows; OCR also produced no rows")

    if not rows:
        warnings.append("no roster rows parsed (layout or text layer changed)")
    if claimed_total is not None and len(rows) != claimed_total:
        warnings.append(f"parsed {len(rows)} rows but the PDF reports {claimed_total}")

    parsed_rows = [
        RosterRow(
            booking_raw=_space(row.get("booking", "")),
            person_name=_person_name(row.get("name", "")),
            age=_parse_age(row.get("age", "")),
            charges=_space(row.get("charges", "")),
            city=_space(row.get("city", "")),
            release_raw=_space(row.get("release", "")),
        )
        for row in rows
    ]
    return RosterParseResult(
        rows=parsed_rows,
        claimed_total=claimed_total,
        page_count=page_count,
        warnings=warnings,
    )