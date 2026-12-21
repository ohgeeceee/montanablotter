# Montana Blotter — Trust & Service Scope

**Status:** Draft for owner and legal review — 2026-12-16  
**Purpose:** Define what “trusted” means for Montana Blotter, what data the service publishes, and what is in scope for the pilot and later nationwide expansion.  
**Note:** This is a product/operations draft, not legal advice. Terms, privacy, licensing, redaction, and retention need review before publication.

---

## 1. Purpose

Montana Blotter is a Montana public-records aggregator covering incidents, jail bookings, warrants, court activity, and related records across 56 counties. The goal is to be a **trusted, source-linked data service**: every record should show where it came from, when it was last seen, and how it was normalized — with a clear correction path when something is wrong.

The service is Montana-first. Nationwide expansion is a later phase and should follow proven Montana coverage, trust, and API operations.

---

## 2. What we publish

Coverage below is from the production database as of 2026-12-16 unless noted.

| Dataset | What it includes | Current coverage | Pilot |
|---|---|---|---|
| Police blotter / incident records | Incident date/time, location, type, narrative/details, officer, charge category, normalized charges | 18,070 records; data in 5 counties (Gallatin, Yellowstone, Missoula, Flathead, Hill) | Yes |
| Jail bookings | Booking number, name, age, booking/release dates, charges/agency, facility, current status | 5,404 bookings; 56 registered counties, with a subset delivering in the last 48 hours | Yes |
| Warrants | Person, county/city, warrant type, charges, issuing agency, issue/bond data, status, source link | 6,599 warrants; data in 6 counties (Lewis and Clark, Flathead, Rosebud, Ravalli, Sheridan, Jefferson) | Yes |
| Court cases / filings / events | Case captions, numbers, court, charges, disposition, filings, hearing events | 130 cases, 2,593 filings, 14 events; all currently tied to Lewis and Clark courts (Montana Supreme Court, Water Court, Tax Appeal Board) | Limited / phase 2 |
| Missing persons | Missing-person profiles and status | Separate dataset; not part of this API pilot | No |
| Code violations, civil filings, license sanctions | Registry-level sources and any ingested rows | Registries exist; no rows ingested yet for the 56 civil-filing, 5 code-violation, and 14 license-board sources tracked in source health | No |

Coverage is uneven by design: some counties publish machine-readable data, some publish PDFs/portals that require browser rendering, and some publish nothing online. The public coverage page must show this rather than implying statewide completeness.

---

## 3. What “trusted” means

- **Source attribution:** every record includes a source URL/portal and the last time the source was seen. Where a source has no stable URL, the record shows the publisher and ingestion path.
- **Provenance:** ingestion source, fetch time, parser/normalization version, and confidence where available. Normalized charges and crosswalk versions are stored separately from raw text.
- **Freshness:** dataset-specific targets. Current source-health thresholds are jail/blotter 24h warning / 48h stale; court 48h warning / 72h stale; code violations/civil filings/license sanctions 72h / 168h. The public page should show last-success and staleness by source/county.
- **Accuracy:** a public correction/flag path with an owner review, an SLA, and an audit log. Blotter and jail data are often rapidly changing; corrections should be recorded without silently deleting history.
- **Uptime:** a status page, incident communications, and a defined API availability target (for example, 99.5% monthly for the pilot API; final number to be set with legal/operations).
- **Limitations:** public records only; not an official record; not legal advice; completeness is not guaranteed; sealed, juvenile, and sensitive records are excluded or handled under policy; third-party portals can change or block access.
- **Privacy:** follow the existing redaction rules for warrants/person names; mask or omit dates of birth and other sensitive fields where required; do not publish mugshots or photos unless an explicit policy and source rights allow it.
- **Data rights:** public-records terms, attribution, redistribution/API licensing, and commercial-use terms need legal review. The pilot should start with attribution-required, non-redistributed access and a clear paid-bulk path later.

---

## 4. Scope and expansion

- **Current scope:** Montana, 56 counties, the datasets above. The pilot API covers 10 counties selected for multi-dataset coverage and data volume.
- **Pilot scope:** read-only records, jail bookings, warrants, and court lookup for the 10 pilot counties, with a documented OpenAPI spec, rate limits, and source/freshness metadata.
- **Later expansion:** additional Montana counties as sources are fixed or requested; then neighboring states/other states using reusable ingestion/normalization adapters and state-specific legal review. Nationwide is not a single scrape — it is a coverage, licensing, and trust program.
- **Mobile app:** a distribution channel, not the core data product. It should consume the same API and provenance model as the web/embedded surfaces.

---

## 5. Trust surfaces

- Public coverage/limitations page by county and dataset.
- Record-level “source, last seen, last corrected” information.
- Correction/flag form with status and audit trail.
- Status page and incident notices.
- API documentation, OpenAPI spec, rate-limit/attribution rules, and a data-licensing page.
- Regular coverage/accuracy report published after the pilot.

## 6. Open decisions

1. Final freshness SLAs and API availability target.
2. API pricing/tiering and redistribution/commercial-use terms.
3. Redaction policy for names, dates of birth, photos/mugshots, and juvenile/sensitive records.
4. Whether warrants remain a paid/gated product in the pilot or are included with attribution.
5. Retention/deletion rules for raw source snapshots and user corrections.

---

**Next review:** owner review of scope and coverage; legal review of terms/privacy/licensing; then freeze the pilot scope for implementation.