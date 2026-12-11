"""Probe a CentralSquare public safety portal for a machine-readable roster.

Many agencies publish `portal-<state>-<agency>.centralsquarecloud.com`, an
Angular UI over a FastAPI backend (`/api/portal/...`). The inmate roster is
`POST /api/portal/inmates/load`, which needs an XSRF cookie plus a body of
{in_custody, paging:{start,count}, sorting:{...}}.

    venv/bin/python3 scripts/ops/cs_portal_probe.py --portal portal-mt-lincoln-so
    venv/bin/python3 scripts/ops/cs_portal_probe.py --portal portal-mt-lincoln-so --raw

Prints the resolved payload shape, the record count, and one sample record.
Read-only: only GET/POST search calls, no writes to the agency.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys

import requests
import urllib3

urllib3.disable_warnings()

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SORTING_SHAPES = [
    {"sort_by_column_tag": "name", "sort_descending": False},
    {"sort_column": "name", "sort_order": "asc"},
    {"sort_by": "name", "sort_descending": False},
    [],
]
PAGING_SHAPES = [
    {"start": 0, "count": 25},
    {"page": 1, "page_size": 25},
    {"start": 0, "count": 25, "page": 1, "page_size": 25},
]
CUSTODY_VALUES = [None, True, "", "null"]


def build_session(base: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{base}/inmates",
            "Origin": base,
        }
    )
    session.get(f"{base}/api/portal/config/xsrf_token", timeout=25, verify=False)
    token = session.cookies.get("XSRF-TOKEN")
    if token:
        session.headers["X-XSRF-TOKEN"] = token
        session.headers["X-CSRF-TOKEN"] = token
        print(f"csrf token len={len(token)}")
    else:
        print("WARNING: no XSRF-TOKEN cookie issued")
    return session


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--portal", default="portal-mt-lincoln-so", help="host label, e.g. portal-mt-lincoln-so")
    parser.add_argument("--raw", action="store_true", help="dump the first raw record")
    parser.add_argument("--limit", type=int, default=25)
    args = parser.parse_args()

    base = args.portal if args.portal.startswith("http") else f"https://{args.portal}.centralsquarecloud.com"
    session = build_session(base)

    init = session.get(f"{base}/api/portal/inmates/init", timeout=30, verify=False)
    print(f"init: {init.status_code} {len(init.content)} bytes")
    try:
        cfg = init.json()
        page_cfg = cfg.get("page_config", {})
        print(f"  columns={page_cfg.get('available_columns')}")
        print(f"  filters={page_cfg.get('available_filters')}")
        print(f"  show_juveniles={page_cfg.get('show_juveniles')} dob_format={page_cfg.get('dob_format')}")
    except Exception as exc:  # noqa: BLE001
        print(f"  init not JSON: {exc}")
        return 2

    last_error = None
    for custody, paging, sorting in itertools.product(CUSTODY_VALUES, PAGING_SHAPES, SORTING_SHAPES):
        body = {"in_custody": custody, "paging": dict(paging, count=args.limit), "sorting": sorting}
        resp = session.post(f"{base}/api/portal/inmates/load", json=body, timeout=45, verify=False)
        if resp.status_code == 200:
            data = resp.json()
            records = data.get("results") or data.get("data") or data.get("inmates") or []
            print(f"\nOK payload: {json.dumps({k: body[k] for k in ('in_custody', 'paging')})}")
            print(f"  keys={list(data)[:8]} count={len(records)} total={data.get('total') or data.get('total_count')}")
            if records:
                rec = records[0]
                print(f"  sample keys={sorted(rec)[:18]}")
                if args.raw:
                    print(json.dumps(rec, indent=1)[:1200])
            with open("/opt/montanablotter/reports/cs_portal_probe.json", "w") as fh:
                json.dump({"portal": base, "body": body, "total": data.get("total"), "results": records}, fh, indent=1)
            print("  wrote reports/cs_portal_probe.json")
            return 0
        last_error = resp.text[:400]
    print(f"no payload shape accepted; last error: {last_error}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
