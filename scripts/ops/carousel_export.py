#!/usr/bin/env python3
"""carousel_export.py — build a "craziest calls" carousel from the public /funniest feed.

The funniest feed is produced by the humor scorer (already PII-scrubbed) and
served as JSON. This script pulls it, filters to a date window, ranks by
humor_score, and renders a self-contained HTML carousel (one slide per call,
1080x1920) plus a manifest JSON so a human can review before posting.

Usage:
    venv/bin/python scripts/ops/carousel_export.py --days 7 --out carousel/export
"""
import argparse
import json
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from jinja2 import Template

FEED_URL = "https://mtblotter.com/funniest.json"

# Belt-and-braces: the feed is scrubbed upstream, but never publish something
# that still looks like contact data.
PII_PATTERNS = [
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b"),
    re.compile(r"\b\d{3}[-.]\d{3}[-.]\d{4}\b"),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
]

TEMPLATE = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{{ title }}</title>
<style>
  :root { --ink:#f2f2f2; --dim:#9aa3ad; --bg:#0b0d10; --red:#ff4d4d; --card:#14181d; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--ink);
         font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; }
  .track { display:flex; overflow-x:auto; scroll-snap-type:x mandatory; scrollbar-width:none; }
  .track::-webkit-scrollbar { display:none; }
  .slide { flex:0 0 100vw; min-height:100vh; scroll-snap-align:start;
           display:flex; flex-direction:column; justify-content:space-between;
           padding:7vh 8vw 12vh; background:var(--bg); position:relative; }
  .slide:nth-child(even) { background:var(--card); }
  .kicker { font-size:clamp(14px,2.4vw,20px); letter-spacing:.14em; text-transform:uppercase; color:var(--dim); }
  .county { color:var(--red); font-weight:700; }
  .headline { font-size:clamp(30px,6.4vw,64px); line-height:1.05; margin:24px 0 0; font-weight:800; }
  .details { font-size:clamp(18px,3.6vw,34px); line-height:1.3; margin:28px 0 0; color:#e6e9ec; }
  .foot { display:flex; align-items:center; justify-content:space-between; gap:16px;
          font-size:clamp(13px,2.2vw,18px); color:var(--dim); border-top:1px solid #232830; padding-top:18px; }
  .score { background:var(--red); color:#100; font-weight:800; padding:8px 14px; border-radius:999px; }
  .hook .headline { font-size:clamp(34px,8vw,84px); }
  .outro .details { color:var(--dim); font-size:clamp(16px,3vw,26px); }
  .counter { position:absolute; top:6vh; right:8vw; font-size:clamp(13px,2.2vw,18px); color:var(--dim); }
</style>
</head>
<body>
<div class="track">
  {% for s in slides %}
  <section class="slide {{ s.cls }}">
    <div class="counter">{{ loop.index }} / {{ slides|length }}</div>
    {% if s.kicker %}<div class="kicker">{{ s.kicker }}</div>{% endif %}
    {% if s.headline %}<h1 class="headline">{{ s.headline }}</h1>{% endif %}
    {% if s.details %}<p class="details">{{ s.details }}</p>{% endif %}
    <div class="foot">
      <span>{{ s.left }}</span>
      {% if s.score %}<span class="score">{{ s.score }}</span>{% endif %}
      <span>{{ s.right }}</span>
    </div>
  </section>
  {% endfor %}
</div>
</body>
</html>
""")


def fetch_feed(url):
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.load(resp)


def parse_date(value):
    return datetime.strptime(value, "%m/%d/%y").date()


def has_pii(text):
    return any(pattern.search(text) for pattern in PII_PATTERNS)


def pick(items, days, limit, min_score=2.0):
    cutoff = date.today() - timedelta(days=days)
    kept = []
    dropped = 0
    for item in items:
        if has_pii(item.get("details", "")):
            dropped += 1
            continue
        if parse_date(item["date"]) < cutoff:
            continue
        if item["humor_score"] < min_score:
            continue
        kept.append(item)
    kept.sort(key=lambda i: (i["humor_score"], parse_date(i["date"])), reverse=True)
    return kept[:limit], dropped


def build_slides(chosen, title, window_end):
    dates = sorted(parse_date(i["date"]) for i in chosen)
    span = f"{dates[0]:%b %d}–{dates[-1]:%b %d}" if dates[0] != dates[-1] else f"{dates[0]:%b %d}"
    slides = [{
        "cls": "hook",
        "kicker": "Montana public records",
        "headline": "The funniest calls on file",
        "details": f"{len(chosen)} entries, ranked by how funny the blotter wrote them up. Dated {span}.",
        "left": f"last {span}",
        "right": "mtblotter.com/funniest",
        "score": None,
    }]
    for item in chosen:
        slides.append({
            "cls": "",
            "kicker": f"<span class='county'>{item['county']}</span> &middot; {item['date']} &middot; {item['incident_type']}",
            "headline": item["incident"],
            "details": item["details"],
            "left": f"#{item['id']}",
            "right": item["share_url"].replace("https://mtblotter.com", ""),
            "score": f"{item['humor_score']:.1f}",
        })
    slides.append({
        "cls": "outro",
        "kicker": "Source",
        "headline": "Where this comes from",
        "details": "Public blotter entries collected by mtblotter.com, ranked by the humor scorer. Names and personal details are redacted before publication. Not a ranking of people — just of paperwork.",
        "left": "mtblotter.com",
        "right": "",
        "score": None,
    })
    return slides


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30, help="date window in days (default 30)")
    parser.add_argument("--slides", type=int, default=5, help="max content slides (default 5)")
    parser.add_argument("--min-score", type=float, default=2.0, help="minimum humor_score to include (default 2.0)")
    parser.add_argument("--out", default="carousel/export", help="output directory")
    parser.add_argument("--feed", default=FEED_URL, help="feed URL (default the public funniest JSON)")
    args = parser.parse_args()

    feed = fetch_feed(args.feed)
    items = feed.get("items", [])
    chosen, dropped = pick(items, args.days, args.slides, args.min_score)
    if not chosen:
        print("no entries in window; nothing written", file=sys.stderr)
        return 1
    if len(chosen) < 3:
        print(f"warning: only {len(chosen)} entries in the last {args.days} days — carousel will be thin", file=sys.stderr)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    html_path = out_dir / f"carousel-{today}.html"
    manifest_path = out_dir / f"carousel-{today}.manifest.json"

    slides = build_slides(chosen, f"Top {len(chosen)} funniest calls", date.today())
    html_path.write_text(TEMPLATE.render(title="Montana's funniest calls", slides=slides), encoding="utf-8")

    manifest = {
        "generated": today,
        "days": args.days,
        "feed_items": len(items),
        "dropped_for_pii": dropped,
        "slides": [
            {
                "id": item["id"],
                "county": item["county"],
                "date": item["date"],
                "incident": item["incident"],
                "humor_score": item["humor_score"],
                "share_url": item["share_url"],
            }
            for item in chosen
        ],
        "html": str(html_path),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    print(f"wrote {html_path} ({len(slides)} slides)")
    print(f"wrote {manifest_path}")
    print(f"feed items: {len(items)}  kept: {len(chosen)}  dropped (pii/date): {dropped}")
    for item in chosen:
        print(f"  {item['humor_score']:.1f}  {item['county']:<12} {item['date']}  #{item['id']}  {item['incident'][:60]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())