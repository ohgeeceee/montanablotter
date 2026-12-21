#!/usr/bin/env python3
"""Booking photo (mugshot) ingestion helpers.

County jail rosters expose a booking image in one of two shapes:

* a base64 ``mugshot`` string inside the JSON API payload (CentralSquare /
  Zuercher portals), and
* a URL beside the roster entry (Flathead County's ``images/inmates/<id>.JPG``).

This module normalizes both into a :class:`BookingPhoto` — the original image
bytes plus a small thumbnail — so the ingest pipeline and the storage table
have exactly one shape to deal with.

Images are public records published by the agency. We store a copy so the
listing stays available when the county's host changes or the file is
removed, and we never upscale or retouch anything.
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
from dataclasses import dataclass

import requests
from PIL import Image

logger = logging.getLogger(__name__)

MAX_PHOTO_BYTES = 2 * 1024 * 1024  # 2 MB per image; portal thumbnails are far smaller
MIN_IMAGE_EDGE = 16
MAX_PIXELS = 40_000_000
THUMB_MAX_EDGE = 240
THUMB_JPEG_QUALITY = 82
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}

_PHOTO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; MontanaBlotter/1.0; +https://mtblotter.com)"
    ),
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}

_MIME_BY_FORMAT = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}


@dataclass(frozen=True)
class BookingPhoto:
    """A normalized booking image: full-size bytes + thumbnail bytes."""

    image_bytes: bytes
    thumb_bytes: bytes
    mime: str
    width: int
    height: int
    source_url: str | None = None


def _open_image(raw: bytes) -> Image.Image | None:
    """Decode and validate an image, returning a loaded PIL image or None."""
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception:  # noqa: BLE001 - corrupt or non-image payload
        return None
    if im.format not in ALLOWED_FORMATS:
        return None
    if im.width < MIN_IMAGE_EDGE or im.height < MIN_IMAGE_EDGE:
        return None
    if im.width * im.height > MAX_PIXELS:
        return None
    return im


def _looks_like_image(raw: bytes) -> bool:
    if not raw:
        return False
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
    except Exception:  # noqa: BLE001
        return False
    return True


def decode_photo_payload(value: object) -> bytes | None:
    """Decode a base64 string / data URL / raw bytes into image bytes.

    Returns None for empty, oversized, or non-image payloads. URLs are not
    handled here — use :func:`load_photo` when the value may be a link.
    """
    if not value:
        return None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.startswith("data:"):
            _header, sep, payload = text.partition(",")
            if not sep:
                return None
            text = payload
        try:
            raw = base64.b64decode(text, validate=False)
        except (binascii.Error, ValueError):
            return None
    if not raw or len(raw) > MAX_PHOTO_BYTES:
        return None
    if not _looks_like_image(raw):
        return None
    return raw


def make_thumbnail(im: Image.Image) -> bytes:
    """Return a JPEG thumbnail of at most THUMB_MAX_EDGE on the long edge."""
    rgb = im.convert("RGB")
    rgb.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE), Image.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=THUMB_JPEG_QUALITY, optimize=True)
    return buf.getvalue()


def prepare_photo(raw: bytes, source_url: str | None = None) -> BookingPhoto | None:
    """Build a :class:`BookingPhoto` from decoded image bytes, or None."""
    im = _open_image(raw)
    if im is None:
        return None
    return BookingPhoto(
        image_bytes=raw,
        thumb_bytes=make_thumbnail(im),
        mime=_MIME_BY_FORMAT.get(im.format or "", "application/octet-stream"),
        width=im.width,
        height=im.height,
        source_url=source_url,
    )


def download_photo(url: str, timeout: float = 30.0) -> bytes | None:
    """Download an image URL with size limits, returning bytes or None."""
    try:
        resp = requests.get(
            url,
            headers=_PHOTO_HEADERS,
            timeout=timeout,
            stream=True,
        )
    except requests.RequestException as exc:
        logger.warning("photo download failed %s: %s", url, exc)
        return None
    if resp.status_code != 200:
        logger.warning("photo download HTTP %s for %s", resp.status_code, url)
        return None
    length = resp.headers.get("Content-Length")
    if length:
        try:
            if int(length) > MAX_PHOTO_BYTES:
                return None
        except ValueError:
            pass
    raw = resp.raw.read(MAX_PHOTO_BYTES + 1, decode_content=True)
    if not raw or len(raw) > MAX_PHOTO_BYTES:
        return None
    if not _looks_like_image(raw):
        logger.warning("photo download is not an image: %s", url)
        return None
    return raw


def load_photo(value: object, source_url: str | None = None) -> BookingPhoto | None:
    """Normalize a mugshot from any source shape into a BookingPhoto.

    Accepts raw bytes, base64, a data URL, or an image URL.
    """
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, str) and value.strip().lower().startswith(("http://", "https://")):
        url = value.strip()
        raw = download_photo(url)
        if raw is None:
            return None
        source_url = source_url or url
    else:
        raw = decode_photo_payload(value)
        if raw is None:
            return None
    return prepare_photo(raw, source_url)


def photo_url_for(booking_id: int, sha256: str, *, thumb: bool = False) -> str:
    """Public path for a stored booking photo."""
    kind = "thumb" if thumb else "photo"
    return f"/booking/{booking_id}/{kind}/{sha256}.jpg"
