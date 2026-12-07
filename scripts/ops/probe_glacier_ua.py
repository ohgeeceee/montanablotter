#!/usr/bin/env python3
"""Glacier UA discrimination: repeat alternating trials."""
import urllib.request, time
import requests

URL = "https://glaciercountymt.gov/wp-json/wp/v2/search?search=Active%20Inmate%20Report&per_page=2"
FETCHER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
CURL_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"

def trial(label, fn):
    try:
        n = fn()
        print(f"{label:28} OK bytes={n}")
        return True
    except Exception as e:
        print(f"{label:28} ERR {type(e).__name__}: {str(e)[:80]}")
        return False

for rnd in (1, 2, 3):
    print(f"-- round {rnd}")
    trial("requests fetcher-UA", lambda: len(requests.get(URL, headers={"User-Agent": FETCHER_UA}, timeout=30).text))
    time.sleep(1)
    def no_ua():
        req = urllib.request.Request(URL)
        with urllib.request.urlopen(req, timeout=30) as r:
            return len(r.read())
    trial("urllib no-UA", no_ua)
    time.sleep(1)
    trial("requests curl-UA", lambda: len(requests.get(URL, headers={"User-Agent": CURL_UA}, timeout=30).text))
    time.sleep(1)
    trial("requests default-UA", lambda: len(requests.get(URL, timeout=30).text))
    time.sleep(2)
