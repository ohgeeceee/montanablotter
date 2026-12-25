# Pilot API Slice — Definition and OpenAPI

**Status:** Draft for implementation — 2026-12-16  
**Scope:** Read-only pilot API for the ten candidate counties in `02-coverage-freshness-audit.md`.  
**Goal:** Give trusted integrators a small, stable read-only surface before opening a broader public/B2B API.

---

## 1. Why a pilot slice

The production app already has several API surfaces:

- B2B token-gated endpoints: `/api/v1/data/records`, `/api/v1/data/warrants`, `/api/v1/data/jail-bookings`, `/api/v1/data/posts`, `/api/v1/data/summary` (`app.py`, using `api_data_tokens`).
- Public/paywalled endpoints: `/api/v1/warrants` (warrant access required), `/api/v1/court/lookup` (anonymous, cached), `/api/v1/missing-persons` (anonymous, cached).
- Legacy standalone routes in `services/api/routes.py` (`/api/records`, `/api/stats`, etc.) are documented as not auto-registered; the canonical versions live in `blueprints/api.py`.

A pilot slice should **reuse the canonical query/service layer**, not fork it. It should add a clear pilot gate, county allowlist, stable envelope, and OpenAPI contract.

---

## 2. Pilot scope

**Counties (10):** Lewis and Clark, Flathead, Yellowstone, Missoula, Gallatin, Hill, Cascade, Rosebud, Silver Bow, Ravalli.

**Datasets:**
- Incident records (`records`)
- Jail bookings (`jail_bookings`)
- Warrants (`warrants`)
- Court lookup (`court_cases` / `court_filings` / `court_events`, currently limited to three Lewis and Clark courts)
- Coverage/sources metadata (`jail_booking_sources`, source-health snapshot)

**Not in the pilot:** missing persons, code violations, civil filings, license sanctions, posts/blog, ads/bondsman, writes/uploads, bulk file export, webhooks (phase 2), and any county outside the ten.

**Data policy:** follow the existing redaction rules for warrant names and sensitive fields. Do not expose mugshots/photo URLs in the pilot unless the source rights and policy explicitly allow it. DOB should be masked or omitted. The pilot should return “no data / stale / disabled” states explicitly rather than empty arrays that look like zero records.

---

## 3. Endpoints

All responses use a common envelope:

```json
{
  "data": [],
  "meta": {
    "count": 0,
    "page": 1,
    "per_page": 50,
    "total": 0,
    "data_as_of": "2026-12-16T00:00:00Z",
    "sources": []
  }
}
```

| Endpoint | Purpose | Key filters | Notes |
|---|---|---|---|
| `GET /api/v1/pilot/records` | Incident records | `county`, `since`, `until`, `type`, `q`, `limit`, `page` | Stable sort `date DESC, id DESC`; limit 1–200; expose a safe subset (no full narrative/officer name in bulk pilot). |
| `GET /api/v1/pilot/jail-bookings` | Current/past bookings | `county`, `since`, `status`, `limit`, `page` | Sort `booking_at DESC, id DESC`; include `is_current`; no photos. |
| `GET /api/v1/pilot/warrants` | Warrants | `county`, `status`, `warrant_type`, `q`, `limit`, `page` | Sort `updated_at DESC, id DESC`; apply existing redaction; `issue_date` nullable. |
| `GET /api/v1/pilot/court/lookup` | Court case lookup by name/case number | `name`, `county`, `case_number`, `include_bookings`, `limit` | Reuse `lookup_disposition`; note coverage is limited to three Lewis and Clark courts. |
| `GET /api/v1/pilot/stats` | Dataset/county totals | `county` optional | Counts and `data_as_of`; useful for embed/health checks. |
| `GET /api/v1/pilot/sources` | Coverage/freshness by county/dataset | `county` optional | Source name/URL, status, last success/fetch, freshness, notes. |

**Pagination:** `page` is 1-based; `per_page`/`limit` max 200. Return `total`, `count`, `page`, `per_page`. Use stable tie-breakers (`id`) so pages do not shuffle.

**Filters:** `county` accepts the display name or slug; server normalizes via the county reference table. If a county is not in the pilot allowlist, return `403 pilot_county_not_allowed` (or an empty result with a clear warning — choose one and document it; recommend 403 for explicit unknown counties, empty for valid pilot counties with no data).

**Dates:** accept `YYYY-MM-DD`; normalize internally. Return ISO-8601 timestamps in `meta.data_as_of` and row timestamps where present.

---

## 4. Auth, rate limits, CORS

- **Keyed pilot:** `Authorization: Bearer *** token>` using the existing `api_data_tokens` infrastructure (or a dedicated pilot tier). Log token use, enforce per-minute limits, and support revocation.
- **Anonymous demo:** optional for the embed/explorer, limited per IP (for example, 60 requests/minute) and cached where possible. Do not expose bulk/full-record data anonymously.
- **Recommended limits:** keyed 600/minute; anonymous 60/minute; document them and return `429` with `Retry-After` and `X-RateLimit-*` headers.
- **CORS:** allowlist the pilot embed domains; otherwise same-origin. Do not use wildcard CORS for keyed data.
- **Caching:** short cache (30–120s) for list/stats/sources; no cache for corrections/admin paths. Include `data_as_of` so clients can detect stale responses.
- **Logging:** log method, route, client/token/IP, county filters, status, latency, and rate-limit outcomes; do not log full request bodies with PII.

---

## 5. Error contract

```json
{
  "error": "pilot_county_not_allowed",
  "message": "County is not in the pilot allowlist.",
  "data_as_of": "2026-12-16T00:00:00Z"
}
```

Use stable error codes: `unauthorized`, `invalid_token`, `rate_limited`, `invalid_county`, `pilot_county_not_allowed`, `invalid_filter`, `not_found`, `internal_error`. Return JSON for JSON requests; do not leak SQL or stack traces.

---

## 6. Redaction / privacy

- Reuse `redact_person_name` / `redact_text` behavior for warrants and any person-name fields.
- Mask DOB or omit it; do not include full birth dates in the pilot.
- No photos/mugshots in the pilot unless an explicit policy/source-rights review approves them.
- Exclude sealed/juvenile/sensitive records at ingestion; the API should not be a back door.
- Document that the pilot is not an official record and may be incomplete.

---

## 7. Embeds and webhooks (phase 2)

- **Embed:** a small iframe/JS widget that renders a county/dataset card with source, last-seen, and freshness; the widget should use the same envelope and respect CORS/rate limits. Publish a separate embed guide and sample after the API is stable.
- **Webhooks:** optional signed webhook for new/changed records, phase 2 after the pilot stabilizes. Start with polling/`stats` and `sources`; webhooks add delivery/retry/security complexity.
- **Mobile:** the app should consume the same pilot endpoints (or the canonical B2B endpoints) and display the same source/freshness metadata. Do not build a second data shape for the app.

---

## 8. Implementation plan

1. Add a county reference table/mapper (slug, display name, aliases) and use it in the pilot filters.
2. Add `blueprints/pilot_api.py` with the six endpoints, reusing existing query functions (`records`, `jail_bookings`, `warrants`, `lookup_disposition`, source-health queries). Register it in `app.py` only after tests pass.
3. Add a pilot auth tier/token path or a documented anonymous/IP limit; do not duplicate the B2B auth logic.
4. Add the OpenAPI spec and a developer page snippet; include the 10-county allowlist and examples.
5. Add tests with a temporary DB: pagination/filters, county allowlist, redaction, stale/disabled states, rate limit, error contract, and `data_as_of`.
6. Run the test suite and a live smoke test against a staging/local DB; do not deploy/restart without approval.
7. Publish coverage/freshness alongside the API; update the trust/scope page.

**Acceptance:** a client can query each pilot dataset, get stable paginated results, see source/freshness metadata, receive clear errors for disallowed counties/rate limits, and the OpenAPI spec matches the running routes.

---

## 9. OpenAPI

The companion file `openapi-pilot.yaml` defines the pilot paths, schemas, filters, and examples. It should be regenerated/validated whenever routes or fields change.

---

## 10. Live wire endpoints (2026-12-25)

The daily-brief/wire rollout added token-gated read endpoints for the public products:

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/data/jail-wire` | Latest jail additions, releases, top counties, recent feed runs. |
| `GET /api/v1/data/court-wire` | Upcoming and recent court events plus tracker counts. |
| `GET /api/v1/data/consumer-protection` | Verified code/license counts, quarantine count, recent actions, source registry. |
| `GET /api/v1/data/daily-brief` | Combined daily-brief payload with generated_at as ISO-8601. |

All four use the existing Bearer `api_data_tokens` auth and return the caller's `tier` at the top level. The public pages (`/jail-wire`, `/court-wire`, `/consumer-protection`, `/daily-brief`) and the `/daily-brief.rss` feed are anonymous. The publication gate in `services/consumer/protection.py` is applied both in SQL and in Python; parser artifacts such as “Montana Department” are not rendered.