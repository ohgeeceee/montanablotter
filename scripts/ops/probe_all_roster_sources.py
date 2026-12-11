"""Probe every county's candidate jail-roster URLs and classify what is there.

Read-only. For each of the 56 Montana counties it collects candidate URLs from
(a) the registered `jail_booking_sources.roster_url`, (b) the verified
`county_sources_manifest.md`, then fetches them and follows one level of
roster-looking links. Output: a per-county verdict so we fix the registry with
evidence instead of guesses.

    venv/bin/python3 scripts/ops/probe_all_roster_sources.py
    venv/bin/python3 scripts/ops/probe_all_roster_sources.py --county lincoln
    venv/bin/python3 scripts/ops/probe_all_roster_sources.py --workers 6

Writes reports/roster_probe.json and prints a table.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

APP_ROOT = os.path.dirname(os.path.abspath(__file__))
while not os.path.isfile(os.path.join(APP_ROOT, "config.py")):
    _parent = os.path.dirname(APP_ROOT)
    if _parent == APP_ROOT:
        break
    APP_ROOT = _parent
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

DB_PATH = os.path.join(APP_ROOT, "blotter.db")
MANIFEST = os.path.join(APP_ROOT, "county_sources_manifest.md")
REPORT = os.path.join(APP_ROOT, "reports", "roster_probe.json")

# Deliberately plain: the (KHTML, like Gecko) substring got Glacier County to
# drop every request, so this probe must not share the fetcher's UA.
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
TIMEOUT = 25

ROSTER_WORDS = ("inmate", "roster", "jail", "detention", "booking", "incarcerat", "custody")
# LAST, FIRST or LAST  FIRST  with a comma — the shape of every MT roster report.
NAME_RE = re.compile(r"\b[A-Z][A-Z'\-]{2,}\s*,\s*[A-Z][A-Za-z'\-]{1,}(?:\s+[A-Z])?\b")
DATE_RE = re.compile(r"\b(0?[1-9]|1[0-2])[/-](0?[1-9]|[12]\d|3[01])[/-](\d{2}|\d{4})\b")


def load_candidates() -> dict[str, list[str]]:
    import sqlite3

    cands: dict[str, list[str]] = {}
    conn = sqlite3.connect(DB_PATH)
    for slug, url in conn.execute("SELECT county_slug, roster_url FROM jail_booking_sources"):
        if url:
            cands.setdefault(slug, []).append(url.strip())
    conn.close()

    manifest_text = Path(MANIFEST).read_text(encoding="utf-8", errors="replace")
    slug_by_name = {
        "beaverhead": "beaverhead", "big horn": "big-horn", "blaine": "blaine",
        "broadwater": "broadwater", "carbon": "carbon", "carter": "carter",
        "cascade": "cascade", "chouteau": "chouteau", "custer": "custer",
        "daniels": "daniels", "dawson": "dawson", "deer lodge": "deer-lodge",
        "fallon": "fallon", "fergus": "fergus", "flathead": "flathead",
        "gallatin": "gallatin", "garfield": "garfield", "glacier": "glacier",
        "golden valley": "golden-valley", "granite": "granite", "hill": "hill",
        "jefferson": "jefferson", "judith basin": "judith-basin", "lake": "lake",
        "lewis and clark": "lewis-and-clark", "liberty": "liberty", "lincoln": "lincoln",
        "madison": "madison", "mccone": "mccone", "meagher": "meagher",
        "mineral": "mineral", "missoula": "missoula", "musselshell": "musselshell",
        "park": "park", "petroleum": "petroleum", "phillips": "phillips",
        "pondera": "pondera", "powder river": "powder-river", "powell": "powell",
        "prairie": "prairie", "ravalli": "ravalli", "richland": "richland",
        "roosevelt": "roosevelt", "rosebud": "rosebud", "sanders": "sanders",
        "sheridan": "sheridan", "silver bow": "silver-bow", "stillwater": "stillwater",
        "sweet grass": "sweet-grass", "teton": "teton", "toole": "toole",
        "treasure": "treasure", "valley": "valley", "wheatland": "wheatland",
        "wibaux": "wibaux", "yellowstone": "yellowstone",
    }
    section = None
    for line in manifest_text.splitlines():
        if line.startswith("## "):
            name = line[3:].split("(")[0].strip().lower()
            section = slug_by_name.get(name)
            continue
        if section and "- " in line and "http" in line:
            lowered = line.lower()
            if any(w in lowered for w in ROSTER_WORDS):
                for url in re.findall(r"https?://[^\s)]+", line):
                    if "courts.mt.gov" in url or "vinelink" in url or "mspoa.org" in url:
                        continue
                    if url not in cands.setdefault(section, []):
                        cands[section].append(url)
    return cands


def fetch(url: str):
    import requests

    try:
        resp = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT, allow_redirects=True, verify=False)
    except Exception as exc:  # noqa: BLE001
        return {"url": url, "status": None, "error": f"{type(exc).__name__}: {exc}"[:200]}
    ctype = (resp.headers.get("content-type") or "").lower()
    body = resp.content or b""
    info = {
        "url": url,
        "final_url": resp.url,
        "status": resp.status_code,
        "content_type": ctype,
        "bytes": len(body),
    }
    if "pdf" in ctype or url.lower().endswith(".pdf") or body[:4] == b"%PDF":
        info["kind"] = "pdf"
        text = ""
        try:
            import io

            from pdfminer.high_level import extract_text

            text = extract_text(io.BytesIO(body)) or ""
        except Exception as exc:  # noqa: BLE001
            info["pdf_error"] = str(exc)[:120]
        info["name_hits"] = len(NAME_RE.findall(text))
        info["date_hits"] = len(DATE_RE.findall(text))
        info["text_sample"] = re.sub(r"\s+", " ", text)[:220]
    elif "html" in ctype or b"<html" in body[:2000].lower():
        info["kind"] = "html"
        text = body.decode("utf-8", "replace")
        info["name_hits"] = len(NAME_RE.findall(re.sub(r"<[^>]+>", " ", text)))
        info["date_hits"] = len(DATE_RE.findall(re.sub(r"<[^>]+>", " ", text)))
        links = re.findall(r'href=["\']([^"\']+)["\']', text, re.I)
        info["roster_links"] = [
            l for l in links if any(w in l.lower() for w in ROSTER_WORDS)
        ][:12]
        info["title"] = (re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S) or [None, ""])[1].strip()[:90]
    else:
        info["kind"] = ctype or "other"
    return info


def classify(result: dict) -> str:
    if result.get("error") or not result.get("status"):
        return "UNREACHABLE"
    if result["status"] >= 400:
        return f"HTTP {result['status']}"
    if result.get("name_hits", 0) >= 5:
        return "ROSTER DATA"
    if result.get("kind") == "pdf":
        return "PDF (no names)"
    if result.get("roster_links"):
        return "LANDING (links)"
    return "EMPTY PAGE"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--county", help="single county slug")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--depth", type=int, default=1, help="follow roster links this many levels")
    args = parser.parse_args()

    import urllib3

    urllib3.disable_warnings()

    cands = load_candidates()
    if args.county:
        cands = {k: v for k, v in cands.items() if k == args.county}
        if not cands:
            print(f"no such county slug: {args.county}")
            return 2

    flat = [(slug, url) for slug, urls_ in cands.items() for url in urls_]
    # dedupe by url, keep first county
    seen: set[str] = set()
    unique = []
    for slug, url in flat:
        if url in seen:
            continue
        seen.add(url)
        unique.append((slug, url))

    print(f"probing {len(unique)} URLs across {len(cands)} counties ...")
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda pair: (pair[0], pair[1], fetch(pair[1])), unique))

    by_county: dict[str, list[dict]] = {}
    for slug, url, res in results:
        res["verdict"] = classify(res)
        by_county.setdefault(slug, []).append(res)

    # one follow-up level on landing pages with roster links
    followups = []
    if args.depth:
        import urllib.parse

        for slug, items in by_county.items():
            for item in items:
                for link in (item.get("roster_links") or [])[:3]:
                    absolute = urllib.parse.urljoin(item.get("final_url") or item["url"], link)
                    if absolute not in seen:
                        seen.add(absolute)
                        followups.append((slug, absolute))
        if followups:
            print(f"following {len(followups)} roster links ...")
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                for slug, url, res in pool.map(lambda pair: (pair[0], pair[1], fetch(pair[1])), followups):
                    res["verdict"] = classify(res)
                    res["followed_from"] = True
                    by_county.setdefault(slug, []).append(res)

    out = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "counties": {
            slug: sorted(items, key=lambda r: (-(r.get("name_hits") or 0), r.get("status") or 999))
            for slug, items in by_county.items()
        },
    }
    Path(REPORT).parent.mkdir(exist_ok=True)
    Path(REPORT).write_text(json.dumps(out, indent=1))
    print(f"wrote {REPORT}\n")

    print(f"{'county':<16} {'best verdict':<16} {'detail'}")
    print("-" * 100)
    for slug in sorted(by_county):
        items = out["counties"][slug]
        best = items[0]
        detail = best.get("url", "")[:64]
        print(f"{slug:<16} {best['verdict']:<16} names={best.get('name_hits', 0):<4} {detail}")
    with_data = [s for s, items in out["counties"].items() if items[0]["verdict"] == "ROSTER DATA"]
    print(f"\n{len(with_data)} counties have a fetchable roster at a candidate URL")
    return 0


if __name__ == "__main__":
    sys.exit(main())
