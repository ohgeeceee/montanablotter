#!/usr/bin/env python3
"""oddity_candidates.py — rank blotter entries by "weirdest" signals.

The /funniest feed is keyword-humor based and saturates at a 2.0 baseline because
blotter text is short (avg ~85 chars). This scorer instead looks for the *situation*:
animals, odd vehicles, weather, places, and behavior that reads as an odd call.

Rules:
  * word-boundary regex only — substring hits like "police" -> "ice" are noise
  * NIBRS/boilerplate rows are skipped, not scored
  * sensitive incident types are excluded outright, never ranked low
  * output is a candidate pool + a review preview, never auto-published

Usage:
    venv/bin/python scripts/ops/oddity_candidates.py --days 30
"""
import argparse
import json
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from carousel_export import TEMPLATE  # reuse the slide design

DB = "/opt/montanablotter/blotter.db"

# Never content: violent, self-harm, sexual, or domestic calls.
DENY_TYPE = re.compile(
    r"assault|battery|homicide|suicide|sexual|domestic|kidnap|strangul|"
    r"weapon|death|deceased|killed|overdose|robbery",
    re.I,
)
# Some feeds attach NIBRS boilerplate instead of a narrative.
BOILERPLATE = re.compile(r"NIBRS code:|Statute:|Case status:|Offender:", re.I)

PATTERNS = [
    ("animal", 3, re.compile(
        r"\b(deer|doe|buck|elk|moose|bear|dog|cat|horse|cow|calf|sheep|goat|"
        r"chicken|eagle|hawk|owl|bird|alpaca|antler|coyote|fox|duck)\b", re.I)),
    ("vehicle", 3, re.compile(
        r"\b(pickup|boat|atv|utv|tractor|snowmobile|motorcycle|bicycle|trailer|"
        r"wrong way|flat tire)\b", re.I)),
    ("weather", 2, re.compile(r"\b(mud|ice|snow|flood|blizzard)\b", re.I)),
    ("place", 2, re.compile(
        r"\b(cemetery|church|school|pool|hot tub|roof|chimney|window|mattress|"
        r"fence|barn|silo|well|porch|driveway)\b", re.I)),
    ("behavior", 2, re.compile(
        r"\b(naked|undressed|intoxicated|unidentified|could not determine|"
        r"no further action)\b", re.I)),
]

MIN_SCORE = 3

# Entity nouns used to cluster near-identical calls (two dog reports, etc.)
ENTITY = re.compile(
    r"\b(deer|doe|buck|elk|moose|bear|dog|cat|horse|cow|calf|sheep|goat|chicken|"
    r"eagle|hawk|owl|bird|alpaca|antler|coyote|fox|duck|pickup|boat|atv|utv|"
    r"tractor|snowmobile|motorcycle|bicycle|trailer)\b",
    re.I,
)


def parse_date(value):
    value = (value or "").strip()
    for fmt in ("%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def score(incident, details):
    text = f"{incident or ''} {details or ''}"
    hits = []
    total = 0
    for name, points, pattern in PATTERNS:
        if pattern.search(text):
            hits.append(name)
            total += points
    return total, hits


def collect(conn, cutoff):
    rows = conn.execute(
        "SELECT id, date, county, incident, incident_type, details FROM records"
    ).fetchall()
    candidates, skipped_sensitive, skipped_boilerplate = [], 0, 0
    for row_id, raw_date, county, incident, incident_type, details in rows:
        when = parse_date(raw_date)
        if when is None or when < cutoff:
            continue
        if DENY_TYPE.search(incident_type or ""):
            skipped_sensitive += 1
            continue
        if BOILERPLATE.search(details or ""):
            skipped_boilerplate += 1
            continue
        total, hits = score(incident, details)
        if total < MIN_SCORE:
            continue
        candidates.append({
            "id": row_id,
            "date": when.isoformat(),
            "county": county,
            "incident_type": incident_type,
            "incident": incident,
            "details": (details or "").strip(),
            "score": total,
            "tags": hits,
        })
    candidates.sort(key=lambda c: (-c["score"], c["date"]), reverse=False)
    return candidates, skipped_sensitive, skipped_boilerplate


def theme_key(item):
    text = f"{item['incident']} {item['details']}"
    match = ENTITY.search(text)
    if not match:
        return None
    tag = item["tags"][0] if item["tags"] else "other"
    return (tag, match.group(1).lower())


def dedupe(items):
    """Keep the strongest entry per (signal, entity) so one story can't fill an issue."""
    seen, kept = set(), []
    for item in items:
        key = theme_key(item)
        if key is None:
            kept.append(item)
            continue
        if key in seen:
            continue
        seen.add(key)
        kept.append(item)
    return kept


def build_slides(picked):
    slides = [{
        "cls": "hook",
        "kicker": "Montana public records",
        "headline": "The weirdest calls this month",
        "details": f"{len(picked)} entries, chosen for what deputies were actually called out to. As reported.",
        "left": "mtblotter.com/oddity",
        "right": "funniest feed retired",
        "score": None,
    }]
    for item in picked:
        slides.append({
            "cls": "",
            "kicker": f"<span class='county'>{item['county']}</span> &middot; {item['date']} &middot; {item['incident_type']}",
            "headline": item["incident"],
            "details": item["details"][:600],
            "left": f"#{item['id']}",
            "right": " &middot; ".join(item["tags"]),
            "score": f"{item['score']} pts",
        })
    slides.append({
        "cls": "outro",
        "kicker": "Source",
        "headline": "Where this comes from",
        "details": "Public blotter entries collected by mtblotter.com, ranked by an oddity heuristic (animals, vehicles, weather, places, behavior). Not a judgment of people. Sensitive calls excluded.",
        "left": "mtblotter.com",
        "right": "",
        "score": None,
    })
    return slides


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--top", type=int, default=5, help="slides for the preview")
    parser.add_argument("--out", default="carousel/oddity")
    parser.add_argument("--limit", type=int, default=0, help="cap candidates written (0 = all)")
    args = parser.parse_args()

    cutoff = date.today() - timedelta(days=args.days)
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    candidates, skipped_sensitive, skipped_boilerplate = collect(conn, cutoff)
    conn.close()

    deduped = dedupe(candidates)
    picked = deduped[: max(args.top, 0)]
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()

    pool = {
        "generated": today,
        "days": args.days,
        "cutoff": cutoff.isoformat(),
        "candidates": len(candidates),
        "skipped_sensitive": skipped_sensitive,
        "skipped_boilerplate": skipped_boilerplate,
        "items": candidates[: args.limit] if args.limit else candidates,
    }
    (out_dir / f"oddity-{today}.json").write_text(json.dumps(pool, indent=2), encoding="utf-8")

    if picked:
        html = TEMPLATE.render(title="Weirdest calls in Montana", slides=build_slides(picked))
        (out_dir / f"oddity-preview-{today}.html").write_text(html, encoding="utf-8")

    print(f"window: {cutoff} .. {today}")
    print(f"candidates: {len(candidates)}  deduped: {len(deduped)}  (skipped sensitive: {skipped_sensitive}, boilerplate: {skipped_boilerplate})")
    for item in picked:
        print(f"  {item['score']:>2} pts {','.join(item['tags']):<28} {item['county']:<12} {item['date']}  {item['incident'][:45]}")
        print(f"       {(item['details'] or '')[:150]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())