"""DOC ConWeb adapter.

ConWeb is a public search for convicted felons. The live site is an ASP.NET
form that POSTs to /conweb/Search; some datacenter/IP ranges are rejected by
its WAF. The adapter raises SourceUnavailable in that case so the pipeline can
record the gap instead of guessing. Parsing is deliberately strict: a result
without a DOC ID is not treated as an offender record.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

CONWEB_URL = "https://offendersearch.mt.gov/conweb"
_DOC_ID_RE = re.compile(r"\b(\d{7})\b")


class SourceUnavailable(RuntimeError):
    """The public source blocked or failed the request."""


def parse_offender_results(text: str | None) -> list[dict[str, str]]:
    """Extract offender rows from ConWeb result text.

    ConWeb's markup has changed over time. This parser only returns records
    that carry a seven-digit DOC ID; ambiguous pages yield an empty list, which
    the caller treats as review/unavailable rather than a match.
    """
    body = (text or "").strip()
    if not body:
        return []
    if re.search(r"no (offenders|records|results|matches)", body, re.IGNORECASE):
        return []

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in body.splitlines():
        match = _DOC_ID_RE.search(line)
        if not match:
            continue
        doc_id = match.group(1)
        if doc_id in seen:
            continue
        seen.add(doc_id)
        rows.append({
            "doc_id": doc_id,
            "raw": line.strip()[:800],
        })
    return rows


def _proxy_from_env() -> dict[str, Any] | None:
    raw = (os.environ.get("MB_HTTPS_PROXY") or "").strip()
    if not raw:
        return None
    from urllib.parse import urlparse

    parsed = urlparse(raw)
    if not parsed.hostname:
        return None
    return {
        "server": f"{parsed.hostname}:{parsed.port}",
        "username": parsed.username,
        "password": parsed.password,
    }


def search_offenders(
    first_name: str | None = None,
    last_name: str | None = None,
    doc_id: str | None = None,
    timeout_ms: int = 90000,
) -> dict[str, Any]:
    """Query ConWeb by DOC ID or name and return parsed offender rows.

    Raises SourceUnavailable when the WAF blocks the POST or the page never
    loads. Callers should persist that as a source gap, not as a negative match.
    """
    from playwright.sync_api import sync_playwright

    proxy = _proxy_from_env()
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage"],
    }
    if proxy:
        launch_kwargs["proxy"] = proxy

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("MB_PLAYWRIGHT_EXECUTABLE_PATH", "/snap/bin/chromium"),
            **launch_kwargs,
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 1000},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        try:
            page.goto(CONWEB_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)

            if doc_id:
                page.fill("#OffenderNumber", doc_id)
            else:
                page.fill("#LastName", last_name or "")
                page.fill("#FirstName", first_name or "")

            page.get_by_role("button", name="Submit", exact=True).click()
            page.wait_for_timeout(15000)

            body = page.locator("body").inner_text()
            if "Request Rejected" in body:
                raise SourceUnavailable(
                    "ConWeb returned a WAF 'Request Rejected' page; configure a "
                    "residential proxy or use a manual DOC ID export."
                )
            offenders = parse_offender_results(body)
            return {
                "url": page.url,
                "offenders": offenders,
                "text": body[:20000],
                "parsed": bool(offenders),
            }
        finally:
            browser.close()


def upsert_offender(conn, record: dict[str, Any]) -> int:
    """Insert or update a DOC offender record; return its id."""
    doc_id = (record.get("doc_id") or "").strip()
    if not doc_id:
        raise ValueError("doc_id is required")

    now = "datetime('now')"
    cur = conn.execute(
        f"""
        INSERT INTO doc_offenders (
            doc_id, full_name, last_name, first_name, middle_name, suffix,
            date_of_birth, sex, status, facility, sentence_date, release_date,
            source, raw_json, first_seen_at, last_seen_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'conweb', ?, datetime('now'), datetime('now'), {now})
        ON CONFLICT(doc_id) DO UPDATE SET
            full_name = excluded.full_name,
            last_name = excluded.last_name,
            first_name = excluded.first_name,
            middle_name = excluded.middle_name,
            suffix = excluded.suffix,
            date_of_birth = excluded.date_of_birth,
            sex = excluded.sex,
            status = excluded.status,
            facility = excluded.facility,
            sentence_date = excluded.sentence_date,
            release_date = excluded.release_date,
            raw_json = excluded.raw_json,
            last_seen_at = datetime('now'),
            updated_at = datetime('now')
        """,
        (
            doc_id,
            record.get("full_name"),
            record.get("last_name"),
            record.get("first_name"),
            record.get("middle_name"),
            record.get("suffix"),
            record.get("date_of_birth"),
            record.get("sex"),
            record.get("status"),
            record.get("facility"),
            record.get("sentence_date"),
            record.get("release_date"),
            json.dumps(record, default=str)[:20000],
        ),
    )
    return cur.lastrowid


def link_offender_to_case(case: dict, offender: dict) -> dict:
    """Return a confidence decision for linking a DOC offender to a case.

    DOC IDs or matching DOBs are strong; a shared name alone is review-only.
    """
    from .identity import normalize_dob, numbers_match, split_person_name

    case_name = split_person_name(case.get("defendant_name"))
    offender_name = split_person_name(offender.get("full_name"))
    case_dob = normalize_dob(case.get("date_of_birth"))
    offender_dob = normalize_dob(offender.get("date_of_birth"))

    reasons = ["DOC offender record"]
    if offender.get("doc_id") and case.get("offender_doc_id") and numbers_match(
        offender.get("doc_id"), case.get("offender_doc_id")
    ):
        reasons.append("DOC ID matches case record")
        return {"confidence": "high", "reasons": reasons}
    if case_dob and offender_dob and case_dob == offender_dob:
        reasons.append("date of birth matches")
        return {"confidence": "high", "reasons": reasons}
    reasons.append("name only; no DOC ID or DOB on the case record")
    return {"confidence": "medium", "reasons": reasons}