#!/usr/bin/env python3
"""Probe the currently-broken enabled jail sources: glacier, sanders,
big-horn, and Zuercher counties (carbon/gallatin/madison/stillwater).
Read-only network probes; prints status + first bytes only."""
import re, sys
sys.path.insert(0, "/opt/montanablotter")
import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}

print("== GLACIER fetcher (direct call) ==")
try:
    from services.ingestion.fetchers.public_roster_inmate import fetch_glacier_bookings
    recs = fetch_glacier_bookings("https://glaciercountymt.gov/category/jail-roster/")
    print(f"glacier: {len(recs)} records; sample:", [r.person_name for r in recs[:3]])
except Exception as e:
    print("glacier ERR:", type(e).__name__, str(e)[:200])

print("\n== ZUERCHER /api/portal/inmates/load POST ==")
for slug in ("carbon", "gallatin", "madison", "stillwater", "meagher", "wheatland", "ravalli"):
    base = f"https://{slug}-so-mt.zuercherportal.com"
    try:
        r = requests.post(
            f"{base}/api/portal/inmates/load",
            json={"name": "", "race": "all", "sex": "all", "cell_block": "all",
                  "held_for_agency": "any", "in_custody": "2026-12-07T00:00:00.000Z",
                  "paging": {"start": 0, "count": 2},
                  "sorting": {"sort_by_column_tag": "name", "sort_descending": False}},
            headers={**UA, "Accept": "application/json", "Referer": f"{base}/#/inmates"},
            timeout=30,
        )
        body = r.text[:120].replace("\n", " ")
        print(f"{slug:12} HTTP {r.status_code} ct={r.headers.get('Content-Type','')[:30]} body[:120]={body!r}")
    except Exception as e:
        print(f"{slug:12} ERR {type(e).__name__}: {str(e)[:150]}")

print("\n== SANDERS candidates (POST one letter search) ==")
for base in (
    "https://www.sanderscounty.gov/jms_public",
    "https://co.sanders.mt.us/212/Sheriffs-Office/jms_public",
):
    url = f"{base}/functions/search.php"
    try:
        r = requests.post(url, data={"nx": "", "last": "A", "first": "", "jkt": "", "middle": "", "dob_yr": ""},
                          headers=UA, timeout=30, verify=False)
        txt = re.sub(r"<[^>]+>", " ", r.text)[:160].replace("\n", " ")
        print(f"{url}\n  HTTP {r.status_code} bytes={len(r.text)} text[:160]={txt!r}")
    except Exception as e:
        print(f"{url} ERR {type(e).__name__}: {str(e)[:150]}")

print("\n== SANDERS sheriff page links ==")
try:
    r = requests.get("https://www.sanderscounty.gov/212/Sheriffs-Office", headers=UA, timeout=30)
    links = sorted(set(re.findall(r'href="([^"]*(?:inmate|jail|roster|jms)[^"]*)"', r.text, re.I)))
    print("HTTP", r.status_code, "links:", links[:15])
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:150])

print("\n== BIG HORN detention page links ==")
try:
    r = requests.get("https://www.bighorncountymt.gov/239/Detention", headers=UA, timeout=30)
    links = sorted(set(re.findall(r'href="([^"]*(?:inmate|Citizen|RIMS|jail)[^"]*)"', r.text, re.I)))
    print("HTTP", r.status_code, "links:", links[:15])
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:150])

print("\n== CARBON county sheriff page candidates ==")
for u in ("https://www.carboncountymt.gov/sheriff", "https://carboncountymt.gov/sheriff",
          "https://www.carboncountymt.gov/"):
    try:
        r = requests.get(u, headers=UA, timeout=25)
        links = sorted(set(re.findall(r'href="([^"]*(?:inmate|jail|roster|zuercher)[^"]*)"', r.text, re.I)))
        print(u, "HTTP", r.status_code, "final:", r.url[:80], "links:", links[:10])
    except Exception as e:
        print(u, "ERR", type(e).__name__, str(e)[:120])
