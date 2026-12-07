#!/usr/bin/env python3
"""Glacier transport probe: requests vs urllib vs session-headers."""
import urllib.request, urllib.error
import requests

URL = "https://glaciercountymt.gov/wp-json/wp/v2/search?search=Active%20Inmate%20Report&per_page=2"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

print("== requests (fetcher _get style) ==")
try:
    r = requests.get(URL, headers={"User-Agent": UA}, timeout=45)
    print("OK", r.status_code, len(r.text))
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:160])

print("== requests session + browser headers ==")
try:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "application/json,text/html,*/*",
                      "Accept-Language": "en-US,en;q=0.9", "Connection": "keep-alive"})
    r = s.get(URL, timeout=45)
    print("OK", r.status_code, len(r.text))
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:160])

print("== urllib ==")
try:
    req = urllib.request.Request(URL, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=45) as resp:
        body = resp.read()
        print("OK", resp.status, len(body))
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:160])

print("== urllib no UA ==")
try:
    req = urllib.request.Request(URL)
    with urllib.request.urlopen(req, timeout=45) as resp:
        body = resp.read()
        print("OK", resp.status, len(body))
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:160])

print("== requests HTTP/1.1 forced via adapter ==")
try:
    import http.client
    conn = http.client.HTTPSConnection("glaciercountymt.gov", timeout=45)
    conn.request("GET", "/wp-json/wp/v2/search?search=Active%20Inmate%20Report&per_page=2",
                 headers={"User-Agent": UA, "Accept": "*/*", "Connection": "close"})
    resp = conn.getresponse()
    body = resp.read()
    print("OK", resp.status, len(body))
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:160])
