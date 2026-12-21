"""Daily "front page photo" for the Montana Blotter homepage.

The homepage shows one photograph each day, chosen from the county with the
freshest jail-booking or blotter activity. Photos come from Wikimedia Commons
(real, freely licensed file photos of the community) and are cached locally
with attribution, so the site neither hotlinks nor needs network access while
serving a page.

A cron job calls :func:`build_today` hourly. The homepage only reads
``static/front-page/current.json`` and renders a typographic placeholder when
the cache is missing or stale -- a slow or failed photo fetch can never take
down the front page.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import logging
import os
import re
import sqlite3
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import config

LOGGER = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parents[2]
STATIC_DIR = BASE_DIR / "static"
PHOTO_DIR = STATIC_DIR / "front-page" / "photos"
CURRENT_PATH = STATIC_DIR / "front-page" / "current.json"

USER_AGENT = "MontanaBlotter/1.0 (https://mtblotter.com; support@mtblotter.com)"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"

MIN_WIDTH = 1200
MIN_HEIGHT = 800
THUMB_WIDTH = 1400
MAX_CANDIDATES = 12
CANDIDATE_TTL = timedelta(hours=24)
MIN_IMAGE_BYTES = 20_000

# County seat / best-known town for the most common Montana counties. Falls
# back to the county name itself, which still works for counties whose name is
# a town (Billings? no -- but e.g. "Silver Bow" maps to Butte below).
COUNTY_CITY = {
    "beaverhead": "Dillon",
    "big horn": "Hardin",
    "blaine": "Chinook",
    "broadwater": "Townsend",
    "carbon": "Red Lodge",
    "carter": "Ekalaka",
    "cascade": "Great Falls",
    "chouteau": "Fort Benton",
    "custer": "Miles City",
    "dawson": "Glendive",
    "deer lodge": "Anaconda",
    "fallon": "Baker",
    "fergus": "Lewistown",
    "flathead": "Kalispell",
    "gallatin": "Bozeman",
    "garfield": "Jordan",
    "glacier": "Cut Bank",
    "golden valley": "Circle",
    "granite": "Philipsburg",
    "hill": "Havre",
    "jefferson": "Boulder",
    "judith basin": "Stanford",
    "lake": "Polson",
    "lewis and clark": "Helena",
    "liberty": "Chester",
    "lincoln": "Libby",
    "madison": "Virginia City",
    "mccone": "Circle",
    "meagher": "White Sulphur Springs",
    "mineral": "Superior",
    "missoula": "Missoula",
    "musselshell": "Roundup",
    "park": "Livingston",
    "petroleum": "Winnett",
    "philips": "Malta",
    "pondera": "Conrad",
    "powder river": "Broadus",
    "powell": "Lima",
    "prairie": "Terry",
    "richland": "Sidney",
    "roosevelt": "Wolf Point",
    "rosebud": "Colstrip",
    "sanders": "Thompson Falls",
    "shine": "Ion",
    "silver bow": "Butte",
    "stillwater": "Columbus",
    "stevens": "Fort Shaw",
    "sweet grass": "Big Timber",
    "teton": "Choteau",
    "toole": "Shelby",
    "treasure": "Hysham",
    "valley": "Glasgow",
    "wheatland": "Harlowton",
    "wibaux": "Wibaux",
    "yellowstone": "Billings",
}

_BAD_TITLE = re.compile(
    r"(logo|icons?|flags?|emblem|seal|badge|map|chart|diagram|drawing|painting|"
    r"cartoon|postcard|stamp|coin|banknote|label|cover|book|page)",
    re.I,
)

_SCORE_KEYWORDS = {
    "skyline": 90_000,
    "downtown": 70_000,
    "courthouse": 60_000,
    "city": 40_000,
    "street": 25_000,
    "river": 15_000,
    "mountain": 15_000,
}

# Things that are not a picture of the community: ads, clips, maps, memes.
_BAD_TEXT = re.compile(
    r"\b(?:advertisement|adverts?|collage|dancing|supercharger|postcard|stamps?|"
    r"coins?|banknotes?|logos?|icons?|emblems?|seals?|badges?|maps?|charts|"
    r"diagrams|drawings|paintings|cartoons|labels?|covers?|menus?|signs?|books?|pages?)\b",
    re.I,
)
# A modern file photo is better than a historic engraving/postcard for a
# daily front-page plate.
_HISTORICAL_YEAR = re.compile(r"(?<!\d)(?:18[0-9]{2}|19[0-9]{2})(?!\d)")
_SCENE_KEYWORDS = (
    "skyline",
    "downtown",
    "street",
    "building",
    "buildings",
    "aerial",
    "river",
    "mountain",
    "valley",
    "bridge",
    "park",
    "water",
    "main street",
    "capitol",
    "courthouse",
    "temple",
    "historic district",
    "waterworks",
    "station",
)


# ---------------------------------------------------------------------------
# Area selection
# ---------------------------------------------------------------------------


def _norm_county(value: Optional[str]) -> str:
    """Canonical county key used for cache matching."""
    text = (value or "").strip().lower()
    text = text.replace("&", " and ")
    text = re.sub(r"\.", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _search_query(county: str) -> str:
    key = _norm_county(county)
    city = COUNTY_CITY.get(key)
    if city:
        return f"{city} Montana"
    if key in {"montana", ""}:
        return "Montana"
    return f"{county.strip()} Montana"


def _city_for(county: str) -> str:
    key = _norm_county(county)
    return COUNTY_CITY.get(key) or (county or "Montana").strip()


def select_area(conn: sqlite3.Connection, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """Pick the county/activity type that should anchor today's front page.

    Jail bookings from the last 24 hours win; otherwise blotter entries from
    the past week; otherwise the newest clean post. Returns a small dict the
    template and the image builder share, or ``None`` when the database has
    nothing usable.
    """
    now = now or datetime.now()
    cutoff = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")

    row = conn.execute(
        """
        SELECT county_name, COUNT(*) AS n, MAX(booking_at) AS last_at
        FROM jail_bookings
        WHERE booking_at IS NOT NULL
          AND booking_at >= ?
          AND COALESCE(county_name, '') != ''
        GROUP BY UPPER(county_name)
        ORDER BY last_at DESC, n DESC
        LIMIT 1
        """,
        (cutoff,),
    ).fetchone()
    if row and row["n"]:
        county = row["county_name"]
        latest = conn.execute(
            """
            SELECT facility_name, booking_at
            FROM jail_bookings
            WHERE UPPER(COALESCE(county_name, '')) = UPPER(?)
              AND booking_at IS NOT NULL AND booking_at >= ?
            ORDER BY booking_at DESC
            LIMIT 1
            """,
            (county, cutoff),
        ).fetchone()
        facility = (latest["facility_name"] if latest else "") or ""
        n = int(row["n"])
        if facility:
            detail = (
                f"{n} booking{'s' if n != 1 else ''} at {facility} "
                f"in the last 24 hours."
            )
        else:
            detail = f"{n} booking{'s' if n != 1 else ''} in the last 24 hours."
        return {
            "county": county,
            "kind": "bookings",
            "count": n,
            "detail": detail,
            "link_url": "/jail-bookings",
            "link_text": "See today's bookings",
            "latest_at": row["last_at"],
        }

    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    row = conn.execute(
        """
        SELECT county, COUNT(*) AS n, MAX(date) AS last_at
        FROM records
        WHERE county IS NOT NULL AND county != ''
          AND date IS NOT NULL AND date >= ?
        GROUP BY UPPER(county)
        ORDER BY last_at DESC, n DESC
        LIMIT 1
        """,
        (week_ago,),
    ).fetchone()
    if row and row["n"]:
        county = row["county"]
        n = int(row["n"])
        return {
            "county": county,
            "kind": "records",
            "count": n,
            "detail": (
                f"{n} incident entr{'y' if n == 1 else 'ies'} "
                f"logged in the past week."
            ),
            "link_url": "/blotter",
            "link_text": "See the week's blotter",
            "latest_at": row["last_at"],
        }

    row = conn.execute(
        """
        SELECT county, title
        FROM posts
        WHERE COALESCE(audit_status, 'pending') = 'clean'
        ORDER BY created_at DESC
        LIMIT 1
        """
    ).fetchone()
    county = (row["county"] if row else "") or "Montana"
    if row and row["title"]:
        detail = f"Latest filing: {row['title'][:160]}"
    else:
        detail = "The latest filing from Montana's county blotters."
    return {
        "county": county,
        "kind": "blotter",
        "count": 0,
        "detail": detail,
        "link_url": "/blotter",
        "link_text": "Browse the blotter",
        "latest_at": None,
    }


def _headline(area: dict[str, Any]) -> str:
    county = area.get("county") or "Montana"
    label = county if county.lower().endswith("county") else f"{county} County"
    if area.get("kind") == "bookings":
        n = int(area.get("count") or 0)
        return f"{label}: {n} booking{'s' if n != 1 else ''} in 24 hours"
    if area.get("kind") == "records":
        n = int(area.get("count") or 0)
        return f"{label}: {n} incident entr{'y' if n == 1 else 'ies'} this week"
    return "Today's front page"


# ---------------------------------------------------------------------------
# Wikimedia Commons search
# ---------------------------------------------------------------------------


def _clean_text(value: Any, limit: int = 400) -> str:
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(value))
    text = re.sub(r"\s+", " ", html.unescape(text)).strip()
    return text[:limit]


def _commons_candidates(query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Return ranked, landscape, freely licensed photos for *query*."""
    params = {
        "action": "query",
        "format": "json",
        "formatversion": "2",
        "generator": "search",
        "gsrsearch": query,
        "gsrnamespace": "6",
        "gsrlimit": str(limit),
        "prop": "imageinfo",
        "iiprop": "url|size|extmetadata",
        "iiurlwidth": str(THUMB_WIDTH),
    }
    url = COMMONS_API + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=25) as response:
        payload = json.load(response)

    pages = (payload.get("query") or {}).get("pages") or []
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for page in pages:
        title = page.get("title") or ""
        if not title or _BAD_TITLE.search(title):
            continue
        info = (page.get("imageinfo") or [{}])[0]
        thumb = info.get("thumburl") or info.get("url")
        if not thumb:
            continue
        parsed = urllib.parse.urlparse(thumb)
        if not re.search(r"\.(?:jpe?g|png)$", parsed.path, re.I):
            continue
        thumb = urllib.parse.urlunparse(parsed._replace(query=""))
        width = int(info.get("width") or 0)
        height = int(info.get("height") or 0)
        if width < MIN_WIDTH or height < MIN_HEIGHT or width < height:
            continue

        metadata = info.get("extmetadata") or {}
        artist = _clean_text((metadata.get("Artist") or {}).get("value"), 200)
        if artist.lower() in {"", "unknown author", "unknown"}:
            artist = "Wikimedia Commons contributor"
        license_name = _clean_text((metadata.get("LicenseShortName") or {}).get("value"), 120) or "Creative Commons"
        description = _clean_text((metadata.get("ImageDescription") or {}).get("value"), 400)
        page_url = info.get("descriptionurl") or (
            "https://commons.wikimedia.org/wiki/"
            + urllib.parse.quote(title.replace(" ", "_"))
        )

        if thumb in seen:
            continue
        seen.add(thumb)

        score = width * height
        haystack = f"{title} {description}".lower()
        for keyword, bonus in _SCORE_KEYWORDS.items():
            if keyword in haystack:
                score += bonus

        candidates.append(
            {
                "title": title,
                "page": page_url,
                "thumb": thumb,
                "width": width,
                "height": height,
                "artist": artist,
                "license": license_name,
                "description": description,
                "score": score,
            }
        )

    candidates.sort(key=lambda item: item["score"], reverse=True)
    return _rank_candidates(candidates)


def _rank_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop ads/historics and prefer modern street/city scenes."""

    def haystack(item: dict[str, Any]) -> str:
        return f'{item["title"]} {item["description"]}'.lower()

    usable = [
        item
        for item in candidates
        if not _BAD_TEXT.search(haystack(item))
        and not _HISTORICAL_YEAR.search(haystack(item))
    ]
    scenes = [item for item in usable if any(k in haystack(item) for k in _SCENE_KEYWORDS)]
    ranked = scenes or usable or candidates
    return ranked[:MAX_CANDIDATES]


def _choose_index(now: datetime, count: int) -> int:
    """Deterministic daily rotation through the ranked candidates."""
    if count <= 0:
        return 0
    return (now.timetuple().tm_yday - 1) % count


# ---------------------------------------------------------------------------
# Cache and build
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


def _is_fresh(payload: dict[str, Any], now: datetime) -> bool:
    fetched = payload.get("fetched_at")
    if not fetched:
        return False
    try:
        when = datetime.fromisoformat(str(fetched))
    except ValueError:
        return False
    if when.tzinfo is not None:
        when = when.astimezone().replace(tzinfo=None)
    return now - when <= CANDIDATE_TTL


def _download(url: str, dest: Path) -> None:
    """Download *url* and store it as a resized JPEG at *dest*."""
    from PIL import Image

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read()
    if len(data) < MIN_IMAGE_BYTES:
        raise ValueError(f"image too small: {len(data)} bytes")

    image = Image.open(io.BytesIO(data))
    image.load()
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.convert("RGBA").split()[-1])
        image = background
    else:
        image = image.convert("RGB")

    image.thumbnail((1400, 1400))
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    try:
        image.save(tmp, "JPEG", quality=85, optimize=True, progressive=True)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _build_for_area(
    area: dict[str, Any],
    now: Optional[datetime] = None,
    force: bool = False,
) -> Optional[dict[str, Any]]:
    now = now or datetime.now()
    county = area.get("county") or "Montana"
    key = _norm_county(county)
    city = _city_for(county)
    out_dir = PHOTO_DIR / re.sub(r"[^a-z0-9]+", "-", key).strip("-")[:60]
    out_dir.mkdir(parents=True, exist_ok=True)
    index_path = out_dir / "index.json"

    candidates: list[dict[str, Any]] = []
    if not force:
        cached = _read_json(index_path)
        if cached and cached.get("county_key") == key and _is_fresh(cached, now):
            candidates = cached.get("candidates") or []

    if not candidates:
        candidates = _commons_candidates(_search_query(county))
        if not candidates:
            LOGGER.warning("no Wikimedia candidates for %s (query=%r)", county, _search_query(county))
            return None
        _write_json(
            index_path,
            {
                "county": county,
                "county_key": key,
                "search": _search_query(county),
                "fetched_at": now.isoformat(timespec="seconds"),
                "candidates": candidates,
            },
        )

    candidate = candidates[_choose_index(now, len(candidates))]
    alt = candidate.get("description") or ""
    if len(alt) < 25:
        alt_title = candidate["title"].removeprefix("File:").replace("_", " ")
        alt_title = re.sub(r"\.(?:jpe?g|png)$", "", alt_title, flags=re.I)
        alt_title = re.sub(r"\s*-\s*\d{4,}\s*$", "", alt_title).strip(" ,")
        alt = alt_title or f"{city}, Montana"
    stem = (
        f"{now.date().isoformat()}-"
        f"{hashlib.sha1(candidate['title'].encode('utf-8')).hexdigest()[:8]}"
    )
    file_path = out_dir / f"{stem}.jpg"
    if not file_path.exists() or file_path.stat().st_size < MIN_IMAGE_BYTES:
        _download(candidate["thumb"], file_path)

    license_name = candidate.get("license") or "Creative Commons"
    credit = f"Photo: {candidate.get('artist') or 'Wikimedia Commons contributor'} / Wikimedia Commons"
    if license_name and license_name.lower() not in {"creative commons", "unknown"}:
        credit += f", {license_name}"

    current = {
        "date": now.date().isoformat(),
        "county": county,
        "county_key": key,
        "kind": area.get("kind") or "blotter",
        "count": int(area.get("count") or 0),
        "detail": area.get("detail") or "",
        "link_url": area.get("link_url") or "/blotter",
        "link_text": area.get("link_text") or "Browse the blotter",
        "file": f"/static/front-page/photos/{out_dir.name}/{stem}.jpg",
        "alt": alt,
        "caption": f"{city}, Montana. File photo.",
        "credit": credit,
        "page": candidate.get("page") or "",
        "license": license_name,
        "search": _search_query(county),
        "built_at": now.isoformat(timespec="seconds"),
    }
    _write_json(CURRENT_PATH, current)
    return current


def build_today(
    conn: sqlite3.Connection,
    now: Optional[datetime] = None,
    force: bool = False,
) -> Optional[dict[str, Any]]:
    """Build (or refresh) today's front-page photo and write current.json."""
    area = select_area(conn, now)
    if not area:
        return None
    return _build_for_area(area, now=now, force=force)


def front_page_context(
    conn: sqlite3.Connection,
    now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Return homepage context for the current front-page photo.

    Never raises: a missing or stale cache yields a text-only card rather than
    an error page or a blocked request.
    """
    now = now or datetime.now()
    try:
        area = select_area(conn, now)
        if not area:
            return None
        entry = _read_json(CURRENT_PATH) or {}
        file_url = None
        if (
            entry.get("date") == now.date().isoformat()
            and entry.get("county_key") == _norm_county(area["county"])
            and entry.get("file")
        ):
            candidate = STATIC_DIR / str(entry["file"]).split("/static/", 1)[-1].lstrip("/")
            if candidate.exists() and candidate.stat().st_size >= MIN_IMAGE_BYTES:
                file_url = str(entry["file"])
        if not file_url:
            return {
                **area,
                "headline": _headline(area),
                "kicker": f"Daily front page · {area['county']}",
                "edition": f"Daily edition · {now:%B} {now.day}, {now:%Y}",
                "photo_url": None,
                "photo_alt": "",
                "photo_caption": "Photo pending for today's front page.",
                "photo_credit": "Montana Blotter",
                "photo_credit_url": None,
                "photo_license": "",
            }
        city = _city_for(area["county"])
        return {
            **area,
            "headline": _headline(area),
            "kicker": f"Daily front page · {area['county']}",
            "edition": f"Daily edition · {now:%B} {now.day}, {now:%Y}",
            "photo_url": file_url,
            "photo_alt": entry.get("alt") or f"{city}, Montana",
            "photo_caption": entry.get("caption") or f"{city}, Montana. File photo.",
            "photo_credit": entry.get("credit") or "Wikimedia Commons",
            "photo_credit_url": entry.get("page") or None,
            "photo_license": entry.get("license") or "",
        }
    except Exception:
        LOGGER.exception("front page photo context failed")
        return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Build the Montana Blotter front page photo.")
    parser.add_argument("--build", action="store_true", help="build today's photo (default)")
    parser.add_argument("--county", help="force a county (handy for testing/spot checks)")
    parser.add_argument("--today", help="override today's date (YYYY-MM-DD)")
    parser.add_argument("--force", action="store_true", help="refetch Wikimedia candidates")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    now = datetime.now()
    if args.today:
        try:
            now = datetime.combine(datetime.strptime(args.today, "%Y-%m-%d").date(), now.time())
        except ValueError:
            parser.error("--today must be YYYY-MM-DD")

    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        if args.county:
            area = {
                "county": args.county,
                "kind": "manual",
                "count": 0,
                "detail": "",
                "link_url": "/blotter",
                "link_text": "Browse the blotter",
                "latest_at": None,
            }
            current = _build_for_area(conn, area, now=now, force=args.force)
        else:
            current = build_today(conn, now=now, force=args.force)
    finally:
        conn.close()

    if current:
        print(json.dumps(current, indent=2, ensure_ascii=False))
        return 0
    print("null")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())