#!/usr/bin/env python3
"""Read-only pre-publication review for Montana Blotter.

This script answers one question: what is waiting to go live, and what could
go wrong with it?  It is strictly read-only.

Queues discovered from the codebase (see the module notes at the bottom):

  posts
    The public publication gate is
        COALESCE(posts.audit_status, 'pending') = 'clean'
    in app.py (every public feed/detail/sitemap query), facebook_publisher.py
    (Facebook queue) and services/blotter/auditor.py.  Anything not 'clean'
    is the admin redaction queue in blueprints/admin/ingestion.py
    (/admin/operations/review, approve POST /admin/operations/review/<id>/approve).

  blog_posts
    The blog publication gate is published = 1 (app.py detail/index/sitemap
    routes, services/publishing/news_editor.py).  Rows with published = 0 are
    drafts; the editor reviews them in services/publishing/news_editor.py and
    the admin edits them at /admin/content/blog/<id>/edit.

  story_candidates
    services/publishing/news_editor.py pairs a 'drafted' candidate with an
    unpublished blog post through blog_post_sources(source_url, source_type)
    and either publishes both or records a rejection in blog_draft_reviews.

  agent-queue/civic/*/ITEM.md
    bin/run_civic_publish.py publishes items with status approved/rejected.
    validate_approved() requires audit_status = 'pass', an existing
    audit_report_path, tier in green/yellow/red, related_county, and a known
    publish_target.  Red-tier is blocked in cron without --force-red.

  agent-queue/*/ITEM.md (non-civic)
    Same frontmatter, included only when the item declares a publish target of
    posts or blog_posts.

Safety gates mirrored from the codebase (no scrapers, no writes):
  * audit_status is the publication gate for posts.
  * published is the publication gate for blog posts.
  * services/blotter/auditor.py::_RE_STREET_ADDR flags numbered street
    addresses in records.location/details; this script scans the same fields
    for pending items.
  * scripts/ops/check_offender_labels.py requires every active registrant to
    carry a non-empty offender_type (VIOLENT/SEXUAL/SEXUAL/VIOLENT) and never
    prints a blanket sex-offender label.  This script re-checks the data gate
    and scans item text for blanket labels.
  * services/publishing/news_editor.py rejects drafts whose body contains
    victim/minor/juvenile/age phrasing (SENSITIVE_PATTERNS) or policy
    violations (POLICY_PATTERNS), and caps editorial publishes at 5/day.

Exit codes:
  0 = no high-risk item and no failed global gate
  1 = at least one high-risk item (or a failed global gate)
  2 = database/queue/schema cannot be determined (including missing DB)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

# ---------------------------------------------------------------------------
# Mirrors of codebase constants.  These are deliberately copied, not imported:
# importing services.blotter.auditor runs schema bootstrap, and importing
# services.publishing.news_editor opens a log file.  Both would be side effects.
# ---------------------------------------------------------------------------

# services/blotter/auditor.py::_RE_STREET_ADDR (exact pattern, same intent)
ADDR_RE = re.compile(
    r"\b\d{1,5}\s+(?:[NSEW]\.\s*)?[A-Za-z]+(?:\s+[A-Za-z]+){0,3}"
    r"\s+(?:Street|St\.?|Avenue|Ave\.?|Boulevard|Blvd\.?|Road|Rd\.?"
    r"|Drive|Dr\.?|Lane|Ln\.?|Court|Ct\.?|Way|Place|Pl\.?|Circle|Cir\.?"
    r"|Trail|Trl\.?|Highway|Hwy\.?|Parkway|Pkwy\.?|Loop|Terrace|Ter\.?)",
    re.IGNORECASE,
)

# services/publishing/news_editor.py::SENSITIVE_PATTERNS / POLICY_PATTERNS
SENSITIVE_PATTERNS = [
    (re.compile(r"\bvictim\b", re.IGNORECASE), "victim"),
    (re.compile(r"\bminor\b", re.IGNORECASE), "minor"),
    (re.compile(r"\bjuvenile\b", re.IGNORECASE), "juvenile"),
    (re.compile(r"\b\d{1,2}-year-old\b", re.IGNORECASE), "child_age"),
]
POLICY_PATTERNS = [
    (re.compile(r"historical perspective", re.IGNORECASE), "historical_perspective"),
    (re.compile(r"^\s*//", re.MULTILINE), "comment_line"),
]

# scripts/ops/check_offender_labels.py::BLANKET_LABELS
BLANKET_LABELS = [
    "Registered Sex Offender",
    "registered sex offenders",
    "Sex offender registry",
    "Sex Offender Density",
]

VALID_OFFENDER_TYPES = {"VIOLENT", "SEXUAL", "SEXUAL/VIOLENT"}

# bin/run_civic_publish.py status vocabulary
CIVIC_TERMINAL = {"published", "rejected", "archived", "publish_failed", "done"}
CIVIC_REVIEWABLE = {"approved", "draft", "draft_blocked", "pending", "open", ""}
TARGET_TABLES = {"blog_posts": "blog_posts", "posts": "posts"}

HIGH = "HIGH"
MED = "MED"
INFO = "INFO"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _mask(text: str, keep: int = 4) -> str:
    """Mask a matched snippet, keeping only the tail (mirrors auditor._mask)."""
    if text is None:
        return ""
    text = str(text)
    if len(text) <= 4:
        return "*" * len(text)
    keep_n = max(2, min(keep, len(text) // 4))
    return "*" * (len(text) - keep_n) + text[-keep_n:]


def _mask_snippet(text: str, start: int, end: int, pad: int = 40) -> str:
    """Return a masked, space-collapsed snippet around a match."""
    if not text:
        return ""
    lo = max(0, start - pad)
    hi = min(len(text), end + pad)
    snippet = text[lo:hi].replace("\n", " ").replace("\r", " ")
    matched = text[start:end]
    return snippet.replace(matched, _mask(matched), 1)


def _one_line(text: str, limit: int = 160) -> str:
    flat = re.sub(r"\s+", " ", (text or "")).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _human_count(n: int) -> str:
    return str(n)


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Minimal frontmatter parser compatible with bin/run_civic_publish.py.

    Supports key: value, key: [a, b], quoted strings, and # comments.  It is
    intentionally small; the civic publisher uses the same subset.
    """
    match = re.match(r"\A---\s*\n(?P<fm>.*?)\n---\s*\n(?P<body>.*)\Z", text, re.DOTALL)
    if not match:
        return {}, text
    raw: dict[str, Any] = {}
    for line in match.group("fm").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        raw[key] = _parse_fm_value(value)
    return raw, match.group("body")


def _parse_fm_value(value: str) -> Any:
    if not value:
        return ""
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        return [] if not inner else [_parse_fm_value(part.strip()) for part in inner.split(",")]
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return value[1:-1]
    return value


def _fm_str(item: dict[str, Any], key: str, default: str = "") -> str:
    value = item.get(key, default)
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return "" if value is None else str(value)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class Flag:
    level: str
    code: str
    detail: str = ""

    def render(self) -> str:
        return f"{self.level} {self.code}" + (f"={self.detail}" if self.detail else "")


@dataclass
class Item:
    key: str
    queue: str
    kind: str
    title: str
    county: str
    item_type: str
    flags: list[Flag] = field(default_factory=list)
    show_id: str = ""
    source_path: str = ""

    def add(self, level: str, code: str, detail: str = "") -> None:
        self.flags.append(Flag(level, code, detail))

    def add_if(self, condition: bool, level: str, code: str, detail: str = "") -> None:
        if condition:
            self.add(level, code, detail)

    @property
    def has_high(self) -> bool:
        return any(f.level == HIGH for f in self.flags)

    def flag_text(self, limit: int = 150) -> str:
        if not self.flags:
            return "clean"
        text = "; ".join(f.render() for f in self.flags)
        return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# Database access (read-only by construction)
# ---------------------------------------------------------------------------


class QueueError(Exception):
    pass


def _open_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise QueueError(f"database not found: {db_path}")
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn
    except sqlite3.Error as exc:
        raise QueueError(f"cannot open {db_path} read-only: {exc}") from exc


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _fetch_all(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]


# ---------------------------------------------------------------------------
# Global safety gates
# ---------------------------------------------------------------------------


def _offender_label_gate(conn: sqlite3.Connection) -> tuple[bool, str, int]:
    """Mirror check_offender_labels.py::check_data (read-only).

    Returns (ok, detail, bad_count).  The public app never publishes a
    registrant without an offender_type; a blank type forces a generic label
    and can mislabel a violent offender as sexual.
    """
    if not _table_exists(conn, "sex_offenders"):
        return False, "sex_offenders table missing", 0
    try:
        row = conn.execute(
            """
            SELECT
              SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS active_total,
              SUM(CASE WHEN status='active'
                        AND (COALESCE(offender_type,'')=''
                             OR offender_type NOT IN ('VIOLENT','SEXUAL','SEXUAL/VIOLENT'))
                       THEN 1 ELSE 0 END) AS bad
            FROM sex_offenders
            """
        ).fetchone()
    except sqlite3.Error as exc:
        return False, f"could not read sex_offenders: {exc}", 0
    active = int(row["active_total"] or 0)
    bad = int(row["bad"] or 0)
    if active == 0:
        return False, "sex_offenders has no active rows (registry empty; label path untested)", 0
    if bad:
        return False, f"{bad} active registrant(s) have a blank/offender-type label", bad
    return True, f"active registrants: {active}; blank/unexpected offender_type: 0", 0


def _pii_high_count(conn: sqlite3.Connection, where: str = "1=1") -> int:
    """Count high-severity PII flags across posts matching *where*."""
    if not _table_exists(conn, "posts"):
        return 0
    total = 0
    try:
        rows = conn.execute(
            f"SELECT pii_flags FROM posts WHERE {where} AND pii_flags IS NOT NULL AND pii_flags != ''"
        ).fetchall()
    except sqlite3.Error:
        return 0
    for row in rows:
        try:
            flags = json.loads(row["pii_flags"])
        except (ValueError, TypeError):
            continue
        if not isinstance(flags, list):
            continue
        total += sum(1 for f in flags if isinstance(f, dict) and f.get("severity") == "high")
    return total


def _blanket_label_hits(text: str) -> list[str]:
    if not text:
        return []
    return [label for label in BLANKET_LABELS if label.lower() in text.lower()]


def _sensitive_hits(text: str) -> list[str]:
    hits: list[str] = []
    for pattern, name in SENSITIVE_PATTERNS:
        if pattern.search(text or ""):
            hits.append(name)
    return hits


def _policy_hits(text: str) -> list[str]:
    hits: list[str] = []
    for pattern, name in POLICY_PATTERNS:
        if pattern.search(text or ""):
            hits.append(name)
    return hits


def _addr_hits(text: str, limit: int = 3) -> list[tuple[int, int, str]]:
    """Return (start, end, masked snippet) for address-like matches."""
    hits: list[tuple[int, int, str]] = []
    for match in ADDR_RE.finditer(text or ""):
        hits.append((match.start(), match.end(), _mask_snippet(text or "", match.start(), match.end())))
        if len(hits) >= limit:
            break
    return hits


# ---------------------------------------------------------------------------
# Queue: posts (admin redaction queue / publication gate)
# ---------------------------------------------------------------------------


def _review_posts(conn: sqlite3.Connection) -> list[Item]:
    if not _table_exists(conn, "posts"):
        return []
    sql = """
        SELECT p.id, p.title, p.county, p.agency_name, p.incident_date,
               p.audit_status, p.pii_flags, p.blotter_id, p.summary,
               b.filename AS blotter_file, b.county AS blotter_county
        FROM posts p
        LEFT JOIN blotters b ON b.id = p.blotter_id
        WHERE COALESCE(p.audit_status, 'pending') != 'clean'
        ORDER BY CASE COALESCE(p.audit_status, 'pending')
                   WHEN 'flagged' THEN 0 WHEN 'manual_review' THEN 1 ELSE 2 END,
                 p.id DESC
    """
    items: list[Item] = []
    for row in _fetch_all(conn, sql):
        item = Item(
            key=f"p-{row['id']}",
            queue="posts",
            kind="post",
            title=row.get("title") or "(untitled)",
            county=row.get("county") or row.get("blotter_county") or "unknown",
            item_type=f"post audit={row.get('audit_status') or 'pending'}",
            show_id=str(row["id"]),
        )
        status = row.get("audit_status") or "pending"
        item.add(HIGH, "audit_status", status)

        # Source: the blotter file is the ingestion source.
        if not row.get("blotter_id") or not row.get("blotter_file"):
            item.add(HIGH, "missing_source", "blotter_id/file missing")
        elif not str(row.get("blotter_file")).strip():
            item.add(HIGH, "missing_source", "blotter filename empty")

        # Date: incident_date is the publication date.
        if not str(row.get("incident_date") or "").strip():
            item.add(MED, "missing_date", "incident_date empty")

        # PII flags stored by the auditor (contexts are not printed).
        try:
            flags = json.loads(row.get("pii_flags") or "[]")
        except (ValueError, TypeError):
            flags = []
        if not isinstance(flags, list):
            flags = []
        high = sum(1 for f in flags if isinstance(f, dict) and f.get("severity") == "high")
        med = sum(1 for f in flags if isinstance(f, dict) and f.get("severity") == "medium")
        low = sum(1 for f in flags if isinstance(f, dict) and f.get("severity") == "low")
        if high:
            item.add(HIGH, "pii_high", str(high))
        elif med or low:
            item.add(MED, "pii_flags", f"medium={med} low={low} total={len(flags)}")

        # Street addresses in the source records (details/location).
        if row.get("blotter_id"):
            addr_hits = _record_address_hits(conn, int(row["blotter_id"]))
            if addr_hits["records"]:
                item.add(MED, "addr_records", str(addr_hits["records"]))
            if addr_hits["text"]:
                item.add(MED, "addr_text", str(addr_hits["text"]))
            if addr_hits["residence"]:
                item.add(HIGH, "addr_residence", str(addr_hits["residence"]))

        # Blanket offender labels in the published text.
        text = f"{row.get('title') or ''}\n{row.get('summary') or ''}"
        hits = _blanket_label_hits(text)
        if hits:
            item.add(HIGH, "blanket_label", _one_line(", ".join(hits), 60))

        items.append(item)
    return items


def _record_address_hits(conn: sqlite3.Connection, blotter_id: int) -> dict[str, int]:
    """Count address-like values in records.location/details for a blotter."""
    result = {"records": 0, "text": 0, "residence": 0}
    if not _table_exists(conn, "records"):
        return result
    try:
        rows = conn.execute(
            "SELECT location, details FROM records WHERE blotter_id = ?", (blotter_id,)
        ).fetchall()
    except sqlite3.Error:
        return result
    for row in rows:
        location = row["location"] or ""
        details = row["details"] or ""
        if ADDR_RE.search(location) or ADDR_RE.search(details):
            result["records"] += 1
        if ADDR_RE.search(details):
            result["text"] += 1
        if re.search(
            r"(?i)\b(?:residen(?:ce|t|tial)|home\s+address|personal\s+address|"
            r"lives?\s+at|residing\s+at|domicile|private\s+address)\b",
            f"{location} {details}",
        ):
            result["residence"] += 1
    return result


# ---------------------------------------------------------------------------
# Queue: blog drafts (published = 0)
# ---------------------------------------------------------------------------


def _review_blog_drafts(conn: sqlite3.Connection) -> tuple[list[Item], set[int]]:
    """Return (draft items, set of story_candidate_ids already represented)."""
    if not _table_exists(conn, "blog_posts"):
        return [], set()
    sql = """
        SELECT p.id, p.title, p.slug, p.author, p.created_at, p.updated_at,
               (SELECT COUNT(*) FROM blog_post_sources s WHERE s.blog_post_id = p.id)
                   AS source_count,
               (SELECT MIN(s.source_url) FROM blog_post_sources s
                 WHERE s.blog_post_id = p.id) AS first_source
        FROM blog_posts p
        WHERE p.published = 0
        ORDER BY p.created_at DESC, p.id DESC
    """
    items: list[Item] = []
    represented: set[int] = set()
    for row in _fetch_all(conn, sql):
        item = Item(
            key=f"b-{row['id']}",
            queue="blog",
            kind="blog_draft",
            title=row.get("title") or "(untitled)",
            county="",
            item_type="blog draft",
            show_id=str(row["id"]),
        )
        # County from the linked story candidate when available.
        candidate_id = _candidate_for_blog(conn, int(row["id"]))
        if candidate_id:
            represented.add(candidate_id)
            county = _candidate_county(conn, candidate_id)
            if county:
                item.county = county
            item.add(INFO, "story_candidate", str(candidate_id))

        if not row.get("slug") or not str(row.get("slug")).strip():
            item.add(HIGH, "missing_slug", "slug empty")
        if not row.get("title") or not str(row.get("title")).strip():
            item.add(HIGH, "missing_title", "title empty")
        if not row.get("created_at"):
            item.add(MED, "missing_date", "created_at empty")

        source_count = int(row.get("source_count") or 0)
        if source_count == 0:
            item.add(HIGH, "missing_source", "no blog_post_sources row")
        elif not row.get("first_source"):
            item.add(HIGH, "missing_source", "source_url empty")

        body = _blog_body(conn, int(row["id"]))
        if not body.strip():
            item.add(HIGH, "empty_body", "body empty")
        else:
            sensitive = _sensitive_hits(body)
            if sensitive:
                item.add(HIGH, "sensitive", ",".join(sensitive))
            policy = _policy_hits(body)
            if policy:
                item.add(HIGH, "policy", ",".join(policy))
            addr = _addr_hits(body, limit=3)
            if addr:
                item.add(MED, "addr_text", str(len(addr)))
            blanket = _blanket_label_hits(body)
            if blanket:
                item.add(HIGH, "blanket_label", _one_line(", ".join(blanket), 60))

        # Editorial history: rejections are useful context, not a blocker by
        # themselves, but a draft with only rejections needs a human look.
        reviews = _fetch_all(
            conn,
            "SELECT decision, reason, reviewed_at FROM blog_draft_reviews "
            "WHERE blog_post_id = ? ORDER BY reviewed_at DESC, id DESC",
            (int(row["id"]),),
        )
        rejected = [r for r in reviews if r.get("decision") == "rejected"]
        if reviews and not rejected:
            item.add(INFO, "review_approved", f"{len(reviews)} approval(s)")
        elif rejected:
            item.add(INFO, "review_rejected", f"{len(rejected)} rejection(s)")

        items.append(item)
    return items, represented


def _blog_body(conn: sqlite3.Connection, blog_post_id: int) -> str:
    if not _table_exists(conn, "blog_posts"):
        return ""
    try:
        row = conn.execute("SELECT body FROM blog_posts WHERE id = ?", (blog_post_id,)).fetchone()
    except sqlite3.Error:
        return ""
    return str(row["body"] or "") if row else ""


def _candidate_for_blog(conn: sqlite3.Connection, blog_post_id: int) -> Optional[int]:
    """Find the drafted story candidate linked to a draft via source_url/type."""
    if not _table_exists(conn, "story_candidates") or not _table_exists(conn, "blog_post_sources"):
        return None
    try:
        row = conn.execute(
            """
            SELECT sc.id
            FROM story_candidates sc
            JOIN blog_post_sources bps
              ON bps.source_url = sc.source_url AND bps.source_type = sc.source_type
            WHERE bps.blog_post_id = ? AND sc.status = 'drafted'
            ORDER BY sc.id LIMIT 1
            """,
            (blog_post_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    return int(row["id"]) if row else None


def _candidate_county(conn: sqlite3.Connection, candidate_id: int) -> str:
    if not _table_exists(conn, "story_candidates"):
        return ""
    try:
        row = conn.execute(
            "SELECT facts_json FROM story_candidates WHERE id = ?", (candidate_id,)
        ).fetchone()
    except sqlite3.Error:
        return ""
    if not row:
        return ""
    try:
        facts = json.loads(row["facts_json"] or "{}")
    except (ValueError, TypeError):
        return ""
    return str(facts.get("county") or "") if isinstance(facts, dict) else ""


# ---------------------------------------------------------------------------
# Queue: story candidates (drafted, not represented by a draft post)
# ---------------------------------------------------------------------------


def _review_story_candidates(
    conn: sqlite3.Connection, represented_candidate_ids: set[int]
) -> list[Item]:
    if not _table_exists(conn, "story_candidates"):
        return []
    try:
        rows = _fetch_all(
            conn,
            """
            SELECT id, headline_hint, source_type, source_url, occurred_at,
                   location_label, status, score, facts_json
            FROM story_candidates
            WHERE status = 'drafted'
            ORDER BY score DESC, id DESC
            """,
        )
    except sqlite3.Error:
        return []

    items: list[Item] = []
    for row in rows:
        candidate_id = int(row["id"])
        if candidate_id in represented_candidate_ids:
            # Already represented by a blog draft row; do not duplicate it.
            continue
        item = Item(
            key=f"s-{candidate_id}",
            queue="story",
            kind="story_candidate",
            title=row.get("headline_hint") or "(untitled)",
            county="",
            item_type=f"story candidate ({row.get('source_type') or 'unknown'})",
            show_id=str(candidate_id),
        )
        facts = _parse_facts(row.get("facts_json"))
        if facts:
            item.county = str(facts.get("county") or "")
            item.add(INFO, "facts_keys", ",".join(sorted(facts))[:80])

        if not row.get("source_url"):
            item.add(HIGH, "missing_source", "source_url empty")
        if not row.get("occurred_at"):
            item.add(MED, "missing_date", "occurred_at empty")
        if not row.get("location_label"):
            item.add(MED, "missing_location", "location_label empty")

        text = " ".join(
            [
                str(row.get("headline_hint") or ""),
                str(row.get("location_label") or ""),
                str(facts.get("summary") or "") if isinstance(facts, dict) else "",
            ]
        )
        sensitive = _sensitive_hits(text)
        if sensitive:
            item.add(MED, "sensitive", ",".join(sensitive))
        addr = _addr_hits(text, limit=3)
        if addr:
            item.add(MED, "addr_text", str(len(addr)))
        blanket = _blanket_label_hits(text)
        if blanket:
            item.add(HIGH, "blanket_label", _one_line(", ".join(blanket), 60))
        items.append(item)
    return items


def _parse_facts(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        facts = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return {}
    return facts if isinstance(facts, dict) else {}


# ---------------------------------------------------------------------------
# Queue: agent-queue ITEM.md files (civic + publication-targeted queues)
# ---------------------------------------------------------------------------


def _iter_item_files(root: Path) -> list[Path]:
    queue_root = root / "agent-queue"
    if not queue_root.is_dir():
        return []
    files: list[Path] = []
    # Civic drafts live one level deeper: agent-queue/civic/<draft_id>/ITEM.md.
    for path in sorted(queue_root.glob("civic/*/ITEM.md")):
        if "archive" not in path.parts:
            files.append(path)
    # Other queues keep ITEM.md directly in the profile directory.
    for path in sorted(queue_root.glob("*/ITEM.md")):
        if path.parent.name == "civic" or path.parent.name == "archive":
            continue
        files.append(path)
    return files


def _queue_identity(path: Path) -> tuple[str, bool, str]:
    """Return (table key, is_civic, show id) for an ITEM.md path."""
    is_civic = "civic" in path.parts
    if is_civic:
        # agent-queue/civic/<draft_id>/ITEM.md
        return f"q-civic-{path.parent.name}", True, path.parent.name
    # agent-queue/<profile>/<item>/ITEM.md
    return f"q-{path.parent.name}-{path.stem}", False, path.stem


def _review_queue_items(conn: sqlite3.Connection, root: Path) -> list[Item]:
    items: list[Item] = []
    for path in _iter_item_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        frontmatter, body = _parse_frontmatter(text)
        status = _fm_str(frontmatter, "status")
        target = _fm_str(frontmatter, "publish_target") or _fm_str(frontmatter, "target")
        key, is_civic, show_id = _queue_identity(path)
        if not is_civic:
            # Only publication-targeted items outside the civic queue.
            if target not in TARGET_TABLES and status not in CIVIC_REVIEWABLE:
                continue
        if status in CIVIC_TERMINAL:
            continue
        if not is_civic and target not in TARGET_TABLES:
            continue

        item = Item(
            key=key,
            queue=f"queue:{path.parent.name}",
            kind="queue_item",
            title=_fm_str(frontmatter, "title") or _one_line(body, 80) or "(untitled)",
            county=_fm_str(frontmatter, "related_county") or "unknown",
            item_type=f"queue item ({status or 'no status'})",
            show_id=show_id,
            source_path=str(path),
        )

        audit_status = _fm_str(frontmatter, "audit_status")
        audit_path = _fm_str(frontmatter, "audit_report_path")
        if is_civic:
            if audit_status != "pass":
                item.add(HIGH, "audit_not_pass", audit_status or "missing")
            if not audit_path:
                item.add(HIGH, "missing_audit_path", "audit_report_path not set")
            elif not (path.parent / audit_path).is_file():
                item.add(HIGH, "missing_audit_report", audit_path)
            tier = _fm_str(frontmatter, "tier")
            if tier == "red":
                item.add(MED, "red_tier_blocked", "cron never force-publishes red; manual --force-red only")
            if not _fm_str(frontmatter, "related_county"):
                item.add(HIGH, "missing_related_county", "related_county not set")
            target_table = TARGET_TABLES.get(target)
            if target_table is None:
                item.add(HIGH, "bad_publish_target", target or "missing")
            elif _slug_collision(conn, item, frontmatter, root, target_table):
                item.add(HIGH, "slug_collision", target_table)
        elif target not in TARGET_TABLES:
            item.add(HIGH, "bad_publish_target", target or "missing")

        # Body safety gates mirror the editorial checks.
        sensitive = _sensitive_hits(body)
        if sensitive:
            item.add(HIGH, "sensitive", ",".join(sensitive))
        policy = _policy_hits(body)
        if policy:
            item.add(HIGH, "policy", ",".join(policy))
        addr = _addr_hits(body, limit=3)
        if addr:
            item.add(MED, "addr_text", str(len(addr)))
        blanket = _blanket_label_hits(body)
        if blanket:
            item.add(HIGH, "blanket_label", _one_line(", ".join(blanket), 60))

        items.append(item)
    return items


def _slug_collision(
    conn: Optional[sqlite3.Connection], item: Item, frontmatter: dict[str, Any],
    root: Path, table: str,
) -> bool:
    """Mirror run_civic_publish.compute_slug + slug_exists for a queue item."""
    if conn is None or not _table_exists(conn, table):
        return False
    title = _fm_str(frontmatter, "title") or "untitled"
    draft_id = _fm_str(frontmatter, "draft_id")
    slug_text = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "untitled"
    tail = draft_id[:6] if draft_id else "000000"
    slug = f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}-{slug_text}-{tail}"
    try:
        row = conn.execute(f"SELECT 1 FROM {table} WHERE slug = ? LIMIT 1", (slug,)).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------


def _short(value: str, limit: int) -> str:
    value = _one_line(value, limit)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _print_table(items: list[Item]) -> None:
    ordered = sorted(
        items,
        key=lambda i: (not i.has_high, i.queue, i.key),
    )
    headers = ("ID", "TYPE / COUNTY", "FLAGS", "INSPECT", "APPROVE")
    rows = []
    for item in ordered:
        id_text = item.key
        type_text = _short(f"{item.kind} / {item.county}", 44)
        flags = _short(item.flag_text(), 120)
        inspect = (
            f"--show-civic {item.show_id}"
            if item.queue.startswith("queue:")
            else f"--show {item.show_id}"
        )
        approve = _approve_text(item)
        rows.append((id_text, type_text, flags, inspect, approve))

    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) if rows else len(headers[i]) for i in range(5)]
    widths = [min(w, 60) for w in widths]
    widths[0] = min(widths[0], 12)
    widths[1] = min(widths[1], 46)
    widths[2] = min(widths[2], 90)
    widths[3] = min(widths[3], 34)
    widths[4] = min(widths[4], 60)

    def fmt(row: tuple[str, ...]) -> str:
        cells = []
        for i, value in enumerate(row):
            value = _short(value, widths[i])
            cells.append(value.ljust(widths[i]))
        return "  ".join(cells).rstrip()

    line = "  ".join("-" * w for w in widths)
    print(fmt(headers))
    print(line)
    for row in rows:
        print(fmt(row))


def _approve_text(item: Item) -> str:
    if item.queue == "posts":
        return f"/admin/operations/review/{item.key[2:]}/redact → Mark clean"
    if item.queue == "blog":
        return f"/admin/content/blog/{item.key[2:]}/edit → tick Published"
    if item.queue == "story":
        return "publish linked draft (/admin/content/blog/new) or reject in editor"
    if item.queue.startswith("queue:"):
        return f"bin/run_civic_publish.py --record-id {item.key.split('-', 1)[1]} --dry-run"
    return "see queue docs"


# ---------------------------------------------------------------------------
# --show: read-only detail for one item
# ---------------------------------------------------------------------------


def _show_item(
    conn: sqlite3.Connection,
    root: Path,
    ident: str,
    *,
    civic: bool = False,
) -> int:
    if civic:
        path = root / "agent-queue" / "civic" / ident / "ITEM.md"
        if not path.is_file():
            print(f"ERROR: civic item not found: {path}", file=sys.stderr)
            return 2
        text = path.read_text(encoding="utf-8", errors="replace")
        frontmatter, body = _parse_frontmatter(text)
        print(f"civic item: {path}")
        print(f"status: {_fm_str(frontmatter, 'status') or '(none)'}")
        print(f"audit_status: {_fm_str(frontmatter, 'audit_status') or '(none)'}")
        print(f"audit_report_path: {_fm_str(frontmatter, 'audit_report_path') or '(none)'}")
        if _fm_str(frontmatter, "audit_report_path"):
            report = path.parent / _fm_str(frontmatter, "audit_report_path")
            print(f"audit_report_exists: {report.is_file()}")
        print(f"tier: {_fm_str(frontmatter, 'tier') or '(none)'}")
        print(f"related_county: {_fm_str(frontmatter, 'related_county') or '(none)'}")
        print(f"publish_target: {_fm_str(frontmatter, 'publish_target') or '(none)'}")
        print(f"draft_id: {_fm_str(frontmatter, 'draft_id') or '(none)'}")
        print(f"body_chars: {len(body)}")
        addr = _addr_hits(body, limit=5)
        print(f"address_matches: {len(addr)}")
        for _start, _end, snippet in addr:
            print(f"  - {snippet}")
        sensitive = _sensitive_hits(body)
        if sensitive:
            print(f"sensitive_patterns: {','.join(sensitive)}")
        policy = _policy_hits(body)
        if policy:
            print(f"policy_patterns: {','.join(policy)}")
        blanket = _blanket_label_hits(body)
        if blanket:
            print(f"blanket_labels: {','.join(blanket)}")
        print("READ-ONLY: no writes were made.")
        return 0

    # Try posts, then blog_posts, then story_candidates by id.
    if _table_exists(conn, "posts"):
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (ident,)).fetchone()
        if row:
            return _show_post(conn, dict(row))
    if _table_exists(conn, "blog_posts"):
        row = conn.execute("SELECT * FROM blog_posts WHERE id = ?", (ident,)).fetchone()
        if row:
            return _show_blog(conn, dict(row))
    if _table_exists(conn, "story_candidates"):
        row = conn.execute("SELECT * FROM story_candidates WHERE id = ?", (ident,)).fetchone()
        if row:
            return _show_candidate(conn, dict(row))
    print(f"ERROR: no queue item with id {ident!r} (posts/blog_posts/story_candidates)", file=sys.stderr)
    return 2


def _show_post(conn: sqlite3.Connection, row: sqlite3.Row) -> int:
    post_id = int(row["id"])
    print(f"post id: {post_id}")
    print(f"title: {row.get('title') or ''}")
    print(f"county: {row.get('county') or ''}")
    print(f"agency_name: {row.get('agency_name') or '(empty)'}")
    print(f"incident_date: {row.get('incident_date') or '(empty)'}")
    print(f"audit_status: {row.get('audit_status') or 'pending'}")
    print(f"audited_at: {row.get('audited_at') or '(none)'}")
    print(f"blotter_id: {row.get('blotter_id') if 'blotter_id' in row.keys() else '(unknown)'}")
    flags_raw = row.get("pii_flags") or "[]"
    try:
        flags = json.loads(flags_raw)
    except (ValueError, TypeError):
        flags = []
    if isinstance(flags, list) and flags:
        print(f"pii_flags: {len(flags)} (type/severity/redacted only; contexts withheld)")
        for flag in flags[:10]:
            if isinstance(flag, dict):
                print(
                    "  - "
                    f"{flag.get('pii_type') or '?'} severity={flag.get('severity') or '?'} "
                    f"redacted={_mask(str(flag.get('redacted') or ''))}"
                )
    else:
        print("pii_flags: none")
    blotter_id = row.get("blotter_id")
    if blotter_id:
        addr = _record_address_hits(conn, int(blotter_id))
        print(
            "record_address_matches: "
            f"rows={addr['records']} details={addr['text']} residence_context={addr['residence']}"
        )
        # Show masked snippets from the first matching records.
        if _table_exists(conn, "records"):
            try:
                recs = conn.execute(
                    "SELECT rowid, location, details FROM records WHERE blotter_id = ? LIMIT 200",
                    (int(blotter_id),),
                ).fetchall()
            except sqlite3.Error:
                recs = []
            shown = 0
            for rec in recs:
                for col in (1, 2):  # location, details
                    text = str(rec[col] or "")
                    for match in ADDR_RE.finditer(text):
                        print(f"  record row {rec[0]} {('location' if col == 1 else 'details')}: {_mask_snippet(text, match.start(), match.end())}")
                        shown += 1
                        break
                    if shown >= 5:
                        break
                if shown >= 5:
                    break
    text = f"{row.get('title') or ''}\n{row.get('summary') or ''}"
    addr = _addr_hits(text, limit=5)
    print(f"summary_address_matches: {len(addr)}")
    for _start, _end, snippet in addr:
        print(f"  - {snippet}")
    sensitive = _sensitive_hits(text)
    if sensitive:
        print(f"sensitive_patterns: {','.join(sensitive)}")
    blanket = _blanket_label_hits(text)
    if blanket:
        print(f"blanket_labels: {','.join(blanket)}")
    print("READ-ONLY: no writes were made.")
    return 0


def _show_blog(conn: sqlite3.Connection, row: sqlite3.Row) -> int:
    post_id = int(row["id"])
    print(f"blog_post id: {post_id}")
    print(f"title: {row.get('title') or ''}")
    print(f"slug: {row.get('slug') or ''}")
    print(f"author: {row.get('author') or ''}")
    print(f"published: {row.get('published')}")
    print(f"created_at: {row.get('created_at') or ''}")
    print(f"updated_at: {row.get('updated_at') or ''}")
    source_count = conn.execute(
        "SELECT COUNT(*) FROM blog_post_sources WHERE blog_post_id = ?", (post_id,)
    ).fetchone()[0]
    print(f"source_rows: {source_count}")
    if source_count:
        for src in conn.execute(
            "SELECT source_url, source_type, source_title FROM blog_post_sources "
            "WHERE blog_post_id = ? ORDER BY id LIMIT 5",
            (post_id,),
        ):
            print(f"  - [{src['source_type']}] {src['source_url']}")
    body = str(row.get("body") or "")
    print(f"body_chars: {len(body)}")
    sensitive = _sensitive_hits(body)
    if sensitive:
        print(f"sensitive_patterns: {','.join(sensitive)}")
    policy = _policy_hits(body)
    if policy:
        print(f"policy_patterns: {','.join(policy)}")
    addr = _addr_hits(body, limit=5)
    print(f"body_address_matches: {len(addr)}")
    for _start, _end, snippet in addr:
        print(f"  - {snippet}")
    blanket = _blanket_label_hits(body)
    if blanket:
        print(f"blanket_labels: {','.join(blanket)}")
    reviews = conn.execute(
        "SELECT decision, reason, reviewer_agent, reviewed_at FROM blog_draft_reviews "
        "WHERE blog_post_id = ? ORDER BY reviewed_at DESC, id DESC LIMIT 10",
        (post_id,),
    ).fetchall()
    print(f"reviews: {len(reviews)}")
    for review in reviews:
        print(
            f"  - {review['decision']} by {review['reviewer_agent']} at {review['reviewed_at']}: "
            f"{_one_line(str(review['reason'] or ''), 120)}"
        )
    print("READ-ONLY: no writes were made.")
    return 0


def _show_candidate(conn: sqlite3.Connection, row: sqlite3.Row) -> int:
    candidate_id = int(row["id"])
    print(f"story_candidate id: {candidate_id}")
    print(f"headline: {row.get('headline_hint') or ''}")
    print(f"status: {row.get('status') or ''}")
    print(f"source_type: {row.get('source_type') or ''}")
    print(f"source_url: {row.get('source_url') or ''}")
    print(f"occurred_at: {row.get('occurred_at') or '(empty)'}")
    print(f"location_label: {row.get('location_label') or '(empty)'}")
    print(f"score: {row.get('score')}")
    facts = _parse_facts(row.get("facts_json"))
    if facts:
        print(f"facts_keys: {','.join(sorted(facts))}")
        print(f"county: {facts.get('county') or ''}")
        if facts.get("agency_name"):
            print(f"agency_name: {facts.get('agency_name')}")
        if facts.get("incident_date"):
            print(f"incident_date: {facts.get('incident_date')}")
    summary = str(facts.get("summary") or "") if isinstance(facts, dict) else ""
    text = f"{row.get('headline_hint') or ''}\n{row.get('location_label') or ''}\n{summary}"
    sensitive = _sensitive_hits(text)
    if sensitive:
        print(f"sensitive_patterns: {','.join(sensitive)}")
    addr = _addr_hits(text, limit=5)
    print(f"text_address_matches: {len(addr)}")
    for _start, _end, snippet in addr:
        print(f"  - {snippet}")
    blanket = _blanket_label_hits(text)
    if blanket:
        print(f"blanket_labels: {','.join(blanket)}")
    print("READ-ONLY: no writes were made.")
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _resolve_root() -> Path:
    explicit = os.environ.get("MB_APP_ROOT") or os.environ.get("MB_ROOT")
    if explicit:
        root = Path(explicit).expanduser()
        if not root.is_dir():
            raise QueueError(f"MB_APP_ROOT/MB_ROOT is not a directory: {root}")
        return root
    script_root = Path(__file__).resolve().parents[2]
    if (script_root / "blotter.db").is_file():
        return script_root
    for candidate in (Path("/opt/montanablotter"), Path("/root/montanablotter")):
        if candidate.is_dir():
            return candidate
    raise QueueError("cannot locate the Montana Blotter app root (set MB_APP_ROOT)")


def _print_header(root: Path, db_path: Path, conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("MTB PRE-PUBLISH REVIEW (read-only)")
    print(f"UTC: {now}")
    print(f"root: {root}")
    print(f"db:   {db_path}  [opened mode=ro + PRAGMA query_only]")
    print()

    counts: list[str] = []
    if _table_exists(conn, "posts"):
        total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM posts WHERE COALESCE(audit_status,'pending') != 'clean'"
        ).fetchone()[0]
        counts.append(f"posts: {total} rows, {pending} not clean")
    if _table_exists(conn, "blog_posts"):
        total = conn.execute("SELECT COUNT(*) FROM blog_posts").fetchone()[0]
        drafts = conn.execute("SELECT COUNT(*) FROM blog_posts WHERE published = 0").fetchone()[0]
        counts.append(f"blog_posts: {total} rows, {drafts} draft(s)")
    if _table_exists(conn, "story_candidates"):
        total = conn.execute("SELECT COUNT(*) FROM story_candidates").fetchone()[0]
        drafted = conn.execute(
            "SELECT COUNT(*) FROM story_candidates WHERE status = 'drafted'"
        ).fetchone()[0]
        counts.append(f"story_candidates: {total} rows, {drafted} drafted")
    civic_files = _iter_item_files(root)
    civic_items = [p for p in civic_files if p.parent.name == "civic"]
    counts.append(f"agent-queue ITEM.md: {len(civic_items)} civic, {len(civic_files) - len(civic_items)} other")
    print("queues: " + "; ".join(counts))
    print()


def _print_global_gates(conn: sqlite3.Connection, items: list[Item]) -> bool:
    print("GLOBAL SAFETY GATES")
    ok, detail, bad = _offender_label_gate(conn)
    print(f"  offender labels: {'PASS' if ok else 'FAIL'} — {detail}")
    if not ok:
        items.append(
            Item(
                key="GLOBAL-offender-labels",
                queue="global",
                kind="safety_gate",
                title="Active registrant missing offender_type",
                county="all",
                item_type="global gate",
            )
        )
        items[-1].add(HIGH, "offender_label_gate", detail)

    high_pii = _pii_high_count(
        conn,
        "COALESCE(audit_status,'pending') != 'clean'" if _table_exists(conn, "posts") else "1=0",
    )
    print(f"  high-severity PII flags on non-clean posts: {high_pii}")
    if high_pii:
        print("  note: flagged rows should carry high PII; the per-item pii_high flag is authoritative.")

    print(f"  address regex: mirrored from services/blotter/auditor.py::_RE_STREET_ADDR")
    print(f"  sensitive/policy patterns: mirrored from services/publishing/news_editor.py")
    print(f"  offender blanket labels: mirrored from scripts/ops/check_offender_labels.py")
    print()

    if not ok:
        print(f"  command: /opt/montanablotter/venv/bin/python3 /opt/montanablotter/scripts/ops/check_offender_labels.py")
        print()
    return not ok


def _print_next_actions() -> None:
    print("NEXT ACTIONS (human-approved; this script never publishes or writes)")
    print("  posts:      open /admin/operations/review/<id>/redact, review the redaction, Mark clean")
    print("              (POST /admin/operations/review/<id>/approve requires CONTENT_REVIEW_ROLES + CSRF)")
    print("  blog draft: open /admin/content/blog/<id>/edit, tick Published, or let news_editor.py review it")
    print("  civic:      /opt/montanablotter/venv/bin/python3 /opt/montanablotter/bin/run_civic_publish.py \\")
    print("                --record-id <draft_id> --dry-run   (then human approve)")
    print("  Global:     /opt/montanablotter/venv/bin/python3 /opt/montanablotter/scripts/ops/check_offender_labels.py")
    print()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hermes_prepublish_review.py",
        description="Read-only review of Montana Blotter items awaiting publication.",
    )
    parser.add_argument(
        "--db", default=os.environ.get("MB_DB_PATH", ""),
        help="path to blotter.db (default: $MB_DB_PATH or <root>/blotter.db)",
    )
    parser.add_argument(
        "--show", metavar="ID",
        help="print read-only details for one post/blog/story id and exit",
    )
    parser.add_argument(
        "--show-civic", metavar="DRAFT_ID",
        help="print read-only details for one civic ITEM.md and exit",
    )
    parser.add_argument(
        "--limit", type=int, default=0,
        help="max table rows (0 = all; default all)",
    )
    args = parser.parse_args(argv)

    try:
        root = _resolve_root()
    except QueueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    db_path = Path(args.db).expanduser() if args.db else root / "blotter.db"
    try:
        conn = _open_ro(db_path)
    except QueueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print("ERROR: queue/schema cannot be determined without the database.", file=sys.stderr)
        return 2

    try:
        if args.show_civic:
            return _show_item(conn, root, args.show_civic, civic=True)
        if args.show:
            return _show_item(conn, root, args.show)

        _print_header(root, db_path, conn)
        items: list[Item] = []
        items.extend(_review_posts(conn))

        blog_items, represented_candidates = _review_blog_drafts(conn)
        items.extend(blog_items)
        items.extend(_review_story_candidates(conn, represented_candidates))
        items.extend(_review_queue_items(conn, root))

        # Keep only publication-relevant queues; if none exist we cannot tell.
        if not items and not any(
            _table_exists(conn, t) for t in ("posts", "blog_posts", "story_candidates")
        ) and not _iter_item_files(root):
            print("ERROR: no publication queue or schema found.", file=sys.stderr)
            return 2

        failed_gates = _print_global_gates(conn, items)
        ordered = sorted(items, key=lambda i: (not i.has_high, i.queue, i.key))
        if args.limit and args.limit > 0:
            ordered = ordered[: args.limit]

        scope = (
            f"{len(ordered)} of {len(items)}"
            if args.limit and args.limit > 0 and len(items) > len(ordered)
            else str(len(ordered))
        )
        print(f"PENDING PUBLICATION ({scope} item(s) shown)")
        if not ordered:
            print("  (none)")
            print()
            _print_next_actions()
            print("RESULT: CLEAN — nothing awaiting publication.")
            return 0 if not failed_gates else 1

        print()
        _print_table(ordered)
        print()
        high = sum(1 for i in ordered if i.has_high)
        med = sum(1 for i in ordered if not i.has_high and any(f.level == MED for f in i.flags))
        info = sum(1 for i in ordered if not i.has_high and not any(f.level == MED for f in i.flags))
        print(f"counts: high-risk={high} medium-only={med} clean/notes={info}")
        print("inspect command (per row): "
              f"{Path(__file__).resolve()} --show <ID>   [read-only]")
        print("approve paths: see APPROVE column; nothing here publishes or writes.")
        print()
        _print_next_actions()

        if high:
            print(f"RESULT: HIGH RISK — {high} item(s) need human review before publication.")
            return 1
        if failed_gates:
            print("RESULT: HIGH RISK — a global safety gate failed.")
            return 1
        print("RESULT: CLEAN — no high-risk items (medium notes may still need a look).")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())