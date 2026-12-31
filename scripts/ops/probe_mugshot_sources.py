#!/usr/bin/env python3
"""Probe which jail-roster sources actually serve booking photos.

Read-only: prints, per portal/page, whether a mugshot field or image URL is
present and downloads one sample to check it is a real image.

Usage:
  venv/bin/python3 scripts/ops/probe_mugshot_sources.py [--save-dir DIR]
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import re
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urljoin

_APP_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_APP_ROOT))

import requests  # noqa: E402

from services.ingestion.fetchers.central_square_inmate import (  # noqa: E402
    PAGE_SIZE,
    UA,
    _session,
    portal_base,
)

PORTALS = {
    "lincoln": "https://portal-mt-lincoln-so.centralsquarecloud.com",
    "ravalli": "https://ravalli-so-mt.zuercherportal.com",
    "jefferson": "https://jefferson-so-mt.zuercherportal.com",
    "gallatin": "https://portal-mt-gallatin-so.centralsquarecloudgov.com",
}

FLATHEAD_ROSTER = "https://apps.flathead.mt.gov/jailroster/?report=inmates&sort=lastname"


def _post_load(session, base, day, start=0, count=PAGE_SIZE):
    body = {
        "in_custody": day,
        "paging": {"start": start, "count": count},
        "sorting": {"sort_by_column_tag": "name", "sort_descending": False},
    }
    return session.post(f"{base}/api/portal/inmates/load", json=body, timeout=90)


def probe_portal(name: str, base: str, save_dir: Path) -> None:
    print(f"\n=== {name} ({base}) ===")
    try:
        session = _session(base)
        init = session.get(f"{base}/api/portal/inmates/init", timeout=45)
        print("init:", init.status_code, init.headers.get("content-type"))
        if init.status_code != 200:
            return
        try:
            cfg = init.json()
        except ValueError:
            print("init body:", init.text[:300])
            return
        page_cfg = (cfg.get("page_config") or {})
        print("page_config keys:", sorted(page_cfg.keys()))
        print("available_filters:", page_cfg.get("available_filters"))
        print("dob_format:", page_cfg.get("dob_format"))
        for day in (date.today().isoformat(), "2026-12-11", "2026-01-01"):
            resp = _post_load(session, base, day)
            print(f"load {day}:", resp.status_code,
                  (resp.json().get("total_record_count") if resp.headers.get("content-type","").find("json") >= 0 and resp.text.startswith("{") else resp.text[:120]))
            if resp.status_code == 200:
                try:
                    records = resp.json().get("records") or []
                except ValueError:
                    print("  not json:", resp.text[:200])
                    continue
                print("  records:", len(records))
                if not records:
                    continue
                rec = records[0]
                print("  keys:", sorted(rec.keys()))
                mug = rec.get("mugshot")
                print("  mugshot present:", bool(mug), "type:", type(mug).__name__,
                      "len:", len(mug) if isinstance(mug, str) else "-")
                if isinstance(mug, str) and len(mug) > 100:
                    raw = base64.b64decode(mug.split(",", 1)[-1]) if "," in mug else base64.b64decode(mug)
                    out = save_dir / f"{name}-mugshot.jpg"
                    out.write_bytes(raw)
                    print("  saved:", out, len(raw), "bytes")
                    try:
                        from PIL import Image

                        with Image.open(io.BytesIO(raw)) as im:
                            print("  image:", im.format, im.size)
                    except Exception as exc:  # noqa: BLE001
                        print("  image check failed:", exc)
                break
    except Exception as exc:  # noqa: BLE001
        print("ERROR:", type(exc).__name__, exc)


def probe_flathead(save_dir: Path) -> None:
    print(f"\n=== Flathead ({FLATHEAD_ROSTER}) ===")
    try:
        resp = requests.get(FLATHEAD_ROSTER, headers={"User-Agent": UA}, timeout=60)
        print("status:", resp.status_code, "bytes:", len(resp.content))
        urls = set(re.findall(r"images/inmates/([^\s\"')]+)", resp.text, re.I))
        print("inmate image refs:", len(urls))
        for name in list(urls)[:3]:
            url = urljoin(FLATHEAD_ROSTER, "images/inmates/" + name)
            r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
            print(" ", name, r.status_code, len(r.content), r.headers.get("content-type"))
            if r.status_code == 200 and len(r.content) > 1000:
                out = save_dir / f"flathead-{name}"
                out.write_bytes(r.content)
                try:
                    from PIL import Image

                    with Image.open(io.BytesIO(r.content)) as im:
                        print("   image:", im.format, im.size)
                except Exception as exc:  # noqa: BLE001
                    print("   image check failed:", exc)
    except Exception as exc:  # noqa: BLE001
        print("ERROR:", type(exc).__name__, exc)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--save-dir", default="/home/ubuntu/tmp/mugshot-probe")
    args = parser.parse_args()
    save_dir = Path(args.save_dir)
    save_dir.mkdir(parents=True, exist_ok=True)
    for name, base in PORTALS.items():
        probe_portal(name, base, save_dir)
    probe_flathead(save_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())