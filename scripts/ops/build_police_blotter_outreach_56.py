#!/usr/bin/env python3
"""Build the refreshed 56-county police-blotter outreach list.

Merges the 44 contact-form rows (docs/police_blotter_contact_form_followup.csv)
with the 12 counties that only had a phone/address or a records-contact email,
adds agency names and official URLs, and writes
docs/police_blotter_outreach_56.csv.

Usage:
    venv/bin/python3 scripts/ops/build_police_blotter_outreach_56.py
"""
from __future__ import annotations

import csv
import io
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "docs" / "police_blotter_contact_form_followup.csv"
DST = ROOT / "docs" / "police_blotter_outreach_56.csv"

AGENCY_NAMES = {
    "beaverhead": "Beaverhead County Sheriff's Office",
    "big-horn": "Big Horn County Sheriff's Office",
    "blaine": "Blaine County Sheriff/Coroner's Office",
    "broadwater": "Broadwater County Sheriff's Office",
    "carbon": "Carbon County Sheriff's Office",
    "cascade": "Cascade County Sheriff's Office",
    "chouteau": "Chouteau County Sheriff's Office",
    "custer": "Custer County Sheriff's Office",
    "dawson": "Dawson County Sheriff's Office",
    "deer-lodge": "Deer Lodge County Sheriff's Office",
    "fallon": "Fallon County Sheriff's Office",
    "fergus": "Fergus County Sheriff's Office",
    "flathead": "Flathead County Sheriff's Office",
    "gallatin": "Gallatin County Sheriff's Office",
    "glacier": "Glacier County Sheriff's Office",
    "golden-valley": "Golden Valley County Sheriff's Office",
    "jefferson": "Jefferson County Sheriff's Office",
    "judith-basin": "Judith Basin County Sheriff's Office",
    "lake": "Lake County Sheriff's Office",
    "lewis-and-clark": "Lewis and Clark County Sheriff's Office",
    "lincoln": "Lincoln County Sheriff's Office",
    "madison": "Madison County Sheriff's Office",
    "meagher": "Meagher County Sheriff's Office",
    "mineral": "Mineral County Sheriff's Office",
    "missoula": "Missoula County Sheriff's Office",
    "musselshell": "Musselshell County Sheriff's Office",
    "phillips": "Phillips County Sheriff's Office",
    "powder-river": "Powder River County Sheriff's Office",
    "powell": "Powell County Sheriff's Office",
    "ravalli": "Ravalli County Sheriff's Office",
    "richland": "Richland County Sheriff's Office",
    "roosevelt": "Roosevelt County Sheriff's Office",
    "rosebud": "Rosebud County Sheriff's Office",
    "sanders": "Sanders County Sheriff's Office",
    "sheridan": "Sheridan County Sheriff's Office",
    "silver-bow": "Butte-Silver Bow Sheriff's Office",
    "stillwater": "Stillwater County Sheriff's Office",
    "teton": "Teton County Sheriff's Office",
    "toole": "Toole County Sheriff's Office",
    "treasure": "Treasure County Sheriff's Office",
    "valley": "Valley County Sheriff's Office",
    "wheatland": "Wheatland County Sheriff's Office",
    "wibaux": "Wibaux County Sheriff's Office",
    "yellowstone": "Yellowstone County Sheriff's Office",
}

# Counties that were absent from the 44-row contact-form export. Verified
# from the agencies' own pages and the 2026-12-27 contact research.
EXTRA = {
    "carter": {
        "agency": "Carter County Sheriff's Office",
        "email": "ccso@midrivers.com",
        "phone": "406-775-8749",
        "mailing_address": "PO Box 315, 214 Park Street, Ekalaka, MT 59324",
        "official_url": "https://cartercountymt.gov/services/law_enforcement.php",
        "notes": "Official page lists PO Box 315, 214 Park St; phone 406-775-8749.",
    },
    "daniels": {
        "agency": "Daniels County Sheriff's Office",
        "email": "sheriff@danielscomt.us",
        "phone": "406-487-2691",
        "mailing_address": "",
        "official_url": "https://www.danielscountymt.gov/sheriff",
        "notes": "Mailing address not verified; use contact form/phone.",
    },
    "garfield": {
        "agency": "Garfield County Sheriff's Office",
        "email": "clerk@garfieldcountymt.gov",
        "phone": "406-557-2540",
        "mailing_address": "352 Leavitt Ave, Jordan, MT 59337",
        "official_url": "https://garfieldcountymt.gov/department-contacts/",
        "notes": "County clerk relays; sheriff's direct email not published.",
    },
    "granite": {
        "agency": "Granite County Sheriff's Office",
        "email": "chrisr@granitecosheriff.org",
        "phone": "406-859-3771",
        "mailing_address": "",
        "official_url": "https://www.granitecountymt.gov/Directory.aspx",
        "notes": "Mailing address not verified; staff email published via county directory.",
    },
    "hill": {
        "agency": "Hill County Sheriff/Coroner's Office",
        "email": "moxley@hillso.org",
        "phone": "406-265-2512",
        "mailing_address": "1452 2nd Street West, Havre, MT 59501",
        "official_url": "https://hillcounty.us/departments/sheriff_coroner.php",
        "notes": "Mailing: PO Box 176, Havre, MT 59501. Dispatch ext 2100; records/civil ext 2108. Sheriff: jross@hillso.org.",
    },
    "liberty": {
        "agency": "Liberty County Sheriff's Office",
        "email": "sheriff@libertycountymt.gov",
        "phone": "406-759-5171",
        "mailing_address": "111 1st Street East, Chester, MT 59522",
        "official_url": "https://www.libertycountymt.gov/sheriff",
        "notes": "",
    },
    "mccone": {
        "agency": "McCone County Sheriff's Office",
        "email": "mcso@mcconecountymt.gov",
        "phone": "406-485-3405",
        "mailing_address": "",
        "official_url": "https://mcconecountymt.gov/departments/sheriff-coroner",
        "notes": "Mailing address not verified; use contact form/phone.",
    },
    "park": {
        "agency": "Park County Sheriff's Office",
        "email": "",
        "phone": "406-222-4100",
        "mailing_address": "414 E Callender St, Livingston, MT 59047",
        "official_url": "https://www.parkcountymt.gov/Government-Departments/Sheriff-s-Office/",
        "notes": "Main switchboard 406-222-4100; dispatch 406-222-2050; business/civil 406-222-4172. No published email.",
    },
    "petroleum": {
        "agency": "Petroleum County Sheriff's Office",
        "email": "sheriff@petroleummt.gov",
        "phone": "406-429-6551",
        "mailing_address": "",
        "official_url": "https://petroleumcountymt.org/departments/sheriffs-department/",
        "notes": "Mailing address not verified; use contact form/phone.",
    },
    "pondera": {
        "agency": "Pondera County Sheriff's Office",
        "email": "robert.skorupa@ponderacountymt.gov",
        "phone": "406-271-4060",
        "mailing_address": "20 4th Avenue SW, Conrad, MT 59425",
        "official_url": "https://www.ponderacountymontana.org/sheriff",
        "notes": "",
    },
    "prairie": {
        "agency": "Prairie County Sheriff's Office",
        "email": "info@prairiecountymt.gov",
        "phone": "406-635-5738",
        "mailing_address": "",
        "official_url": "https://prairiecountymt.gov/offices/sheriff/",
        "notes": "Mailing address not verified; use contact form/phone.",
    },
    "sweet-grass": {
        "agency": "Sweet Grass County Sheriff's Office",
        "email": "aronneberg@sgcountymt.gov",
        "phone": "406-932-5143",
        "mailing_address": "",
        "official_url": "https://sgcountymt.gov/government-departments/county-govt/sheriff/",
        "notes": "Mailing address not verified; use contact form/phone.",
    },
}


def main() -> int:
    with SRC.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))

    out = []
    for row in rows:
        slug = (row.get("county") or "").strip()
        out.append(
            {
                "county": slug,
                "agency": AGENCY_NAMES.get(slug, slug.replace("-", " ").title() + " Sheriff's Office"),
                "email": "",
                "contact_form_url": (row.get("contact_form_url") or "").strip(),
                "phone": (row.get("phone") or "").strip(),
                "mailing_address": (row.get("mailing_address") or "").strip(),
                "official_url": "",
                "notes": "",
            }
        )

    for slug, data in EXTRA.items():
        out.append(
            {
                "county": slug,
                "agency": data["agency"],
                "email": data.get("email", ""),
                "contact_form_url": "",
                "phone": data.get("phone", ""),
                "mailing_address": data.get("mailing_address", ""),
                "official_url": data.get("official_url", ""),
                "notes": data.get("notes", ""),
            }
        )

    # De-duplicate on county, keeping the first occurrence.
    seen: set[str] = set()
    deduped = []
    for row in out:
        if row["county"] in seen:
            continue
        seen.add(row["county"])
        deduped.append(row)
    deduped.sort(key=lambda r: r["county"])

    fields = [
        "county",
        "agency",
        "email",
        "contact_form_url",
        "phone",
        "mailing_address",
        "official_url",
        "notes",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields)
    writer.writeheader()
    writer.writerows(deduped)
    DST.write_text(buf.getvalue(), encoding="utf-8")

    print(f"wrote {DST} ({len(deduped)} rows)")
    print(f"unique counties: {len({r['county'] for r in deduped})}")
    print(f"with email: {sum(1 for r in deduped if r['email'])}")
    print(f"with phone: {sum(1 for r in deduped if r['phone'])}")
    print(f"with address: {sum(1 for r in deduped if r['mailing_address'])}")
    print(f"blank address: {[r['county'] for r in deduped if not r['mailing_address']]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())