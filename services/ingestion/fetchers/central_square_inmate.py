"""CentralSquare / Zuercher Suite public portal adapter.

Both Zuercher Suite (`<county>-so-mt.zuercherportal.com`) and CentralSquare
(`portal-mt-<county>-so.centralsquarecloud.com`) expose the same FastAPI
backend behind an Angular portal:

    GET  /api/portal/config/xsrf_token      -> sets XSRF-TOKEN cookie
    GET  /api/portal/inmates/init           -> page config, agencies, races
    POST /api/portal/inmates/load           -> {in_custody, paging, sorting}

`in_custody` is NOT a boolean: it is a snapshot DATE ("YYYY-MM-DD") and the
endpoint returns everyone in custody on that date. A boolean, "", or null is
rejected (null -> string_type error, "" -> 500). That detail is the whole
adapter; everything else is field mapping.

Verified against portal-mt-lincoln-so (28 inmates, 2026-12-11).

    venv/bin/python3 services/ingestion/fetchers/central_square_inmate.py \
        --portal portal-mt-lincoln-so --date 2026-12-11
"""

from __future__ import annotations

import argparse
import hashlib
import html
import logging
import os
import re
import sys
from datetime import date, datetime
from urllib.parse import urlparse

import requests

_APP_ROOT = os.path.dirname(os.path.abspath(__file__))
while not os.path.isfile(os.path.join(_APP_ROOT, "config.py")):
    _parent = os.path.dirname(_APP_ROOT)
    if _parent == _APP_ROOT:
        break
    _APP_ROOT = _parent
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from services.ingestion.models import JailBookingRecord
from services.ingestion.photos import load_photo

logger = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PAGE_SIZE = 200
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def portal_base(roster_url: str) -> str:
    """Accept a full portal URL or a bare host label and return the origin."""
    url = (roster_url or "").strip()
    if not url:
        raise ValueError("no roster_url provided for CentralSquare portal")
    if not url.startswith("http"):
        # A bare label such as "portal-mt-lincoln-so" needs the vendor domain.
        label = url.split("/")[0]
        if "." not in label:
            url = f"{label}.centralsquarecloud.com"
        url = "https://" + url
    scheme, _, rest = url.partition("://")
    host = rest.split("?")[0].split("#")[0].split("/")[0]
    return f"{scheme}://{host}"


def _clean_charges(raw: str) -> str:
    text = (raw or "").replace("<br />", "; ").replace("<br/>", "; ").replace("<br>", "; ")
    text = html.unescape(_TAG_RE.sub(" ", text))
    text = _WS_RE.sub(" ", text).strip(" ;")
    return text[:2000]


def _parse_arrest(value: str) -> str | None:
    if not value:
        return None
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S GMT"):
        try:
            return datetime.strptime(value.strip(), fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _stable_id(host: str, name: str, arrest: str | None, charges: str) -> str:
    digest = hashlib.sha1(
        "|".join([name.upper().strip(), arrest or "", charges[:120]]).encode("utf-8")
    ).hexdigest()[:16]
    label = host.split(".")[0]
    return f"cs:{label}:{digest}"


def _session(base: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{base}/inmates",
            "Origin": base,
        }
    )
    session.get(f"{base}/api/portal/config/xsrf_token", timeout=30)
    token = session.cookies.get("XSRF-TOKEN")
    if token:
        session.headers["X-XSRF-TOKEN"] = token
        session.headers["X-CSRF-TOKEN"] = token
    else:
        logger.warning("CentralSquare portal %s issued no XSRF-TOKEN cookie", base)
    return session


def fetch_centralsquare_bookings(
    roster_url: str,
    snapshot_date: str | None = None,
    max_pages: int = 25,
) -> list[JailBookingRecord]:
    """Fetch everyone in custody on `snapshot_date` from a CentralSquare portal."""
    base = portal_base(roster_url)
    day = snapshot_date or date.today().isoformat()

    session = _session(base)
    init = session.get(f"{base}/api/portal/inmates/init", timeout=45)
    if init.status_code != 200 or "json" not in (init.headers.get("content-type") or ""):
        logger.warning(
            "CentralSquare portal %s init returned %s (%s) — portal may be in maintenance mode",
            base,
            init.status_code,
            (init.headers.get("content-type") or "unknown"),
        )
        return []
    try:
        config = init.json()
    except ValueError:
        logger.warning("CentralSquare init for %s was not JSON", base)
        return []
    available = (config.get("page_config") or {}).get("available_filters") or []
    logger.info("CentralSquare portal %s filters=%s", base, page_cfg_filters(available))

    collected: list[dict] = []
    start = 0
    total = None
    for _ in range(max_pages):
        body = {
            "in_custody": day,
            "paging": {"start": start, "count": PAGE_SIZE},
            "sorting": {"sort_by_column_tag": "name", "sort_descending": False},
        }
        resp = session.post(f"{base}/api/portal/inmates/load", json=body, timeout=90)
        if resp.status_code != 200:
            logger.warning(
                "CentralSquare %s load failed %s: %s", base, resp.status_code, resp.text[:200]
            )
            break
        payload = resp.json()
        records = payload.get("records") or []
        total = payload.get("total_record_count") or total
        collected.extend(records)
        if not records or (total is not None and len(collected) >= int(total)):
            break
        start += len(records)

    logger.info(
        "CentralSquare %s in_custody=%s total=%s fetched=%s", base, day, total, len(collected)
    )

    host = urlparse(base).hostname or base
    out: list[JailBookingRecord] = []
    for rec in collected:
        name = (rec.get("name") or "").strip()
        if not name or "," not in name:
            continue
        if str(rec.get("is_juvenile")).lower() == "true":
            # The portal hides juvenile detail; never publish a juvenile record.
            continue
        charges = _clean_charges(rec.get("hold_reasons") or "")
        arrest = _parse_arrest(rec.get("arrest_date") or "")
        age_digits = re.sub(r"\D", "", str(rec.get("dob") or ""))
        age = int(age_digits) if age_digits and len(age_digits) <= 3 else None
        photo = load_photo(rec.get("mugshot"))
        out.append(
            JailBookingRecord(
                source_record_id=_stable_id(host, name, arrest, charges),
                person_name=name,
                age=age,
                booking_number="",
                booking_at=arrest,
                charges_summary=charges,
                source_url=f"{base}/inmates",
                photo=photo,
            )
        )
    return out


def page_cfg_filters(values) -> list[str]:
    return [str(v) for v in (values or [])]


# Backwards-compatible alias used by the jail_bookings dispatch.
fetch_centralsquare_inmate_bookings = fetch_centralsquare_bookings


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--portal", required=True, help="host label or URL")
    parser.add_argument("--date", help="snapshot date YYYY-MM-DD (default today)")
    args = parser.parse_args()
    records = fetch_centralsquare_bookings(args.portal, args.date)
    print(f"{len(records)} records")
    for rec in records[:10]:
        print(f"  {rec.person_name:<32} age={rec.age} booked={rec.booking_at} {rec.charges_summary[:60]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
