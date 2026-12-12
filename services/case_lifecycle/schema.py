"""Arrest-to-disposition case lifecycle persistence.

The lifecycle model is deliberately conservative: a jail booking is only linked
to a court case (or a DOC offender record) when identity evidence supports it.
A shared name is a candidate, not a link.
"""
from __future__ import annotations

SCHEMA = """
CREATE TABLE IF NOT EXISTS doc_offenders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT UNIQUE,
    full_name TEXT,
    last_name TEXT,
    first_name TEXT,
    middle_name TEXT,
    suffix TEXT,
    date_of_birth TEXT,
    sex TEXT,
    status TEXT,
    facility TEXT,
    sentence_date TEXT,
    release_date TEXT,
    source TEXT NOT NULL DEFAULT 'conweb',
    raw_json TEXT,
    first_seen_at TEXT,
    last_seen_at TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS case_lifecycle_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL,
    booking_id INTEGER,
    offender_id INTEGER,
    confidence TEXT NOT NULL DEFAULT 'low',
    score INTEGER NOT NULL DEFAULT 0,
    reasons TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'review',
    reviewed_by TEXT,
    reviewed_at TEXT,
    notes TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (case_id, booking_id),
    UNIQUE (case_id, offender_id)
);

CREATE TABLE IF NOT EXISTS case_lifecycle_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    event_date TEXT,
    event_title TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    confidence TEXT NOT NULL DEFAULT 'high',
    details TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE (case_id, event_type, source_type, source_id)
);

CREATE INDEX IF NOT EXISTS idx_case_lifecycle_links_status
    ON case_lifecycle_links (status, case_id);
CREATE INDEX IF NOT EXISTS idx_case_lifecycle_events_case
    ON case_lifecycle_events (case_id, event_date);
CREATE INDEX IF NOT EXISTS idx_doc_offenders_doc_id
    ON doc_offenders (doc_id);
"""