#!/usr/bin/env python3
"""
Aggregate per-profile raw digest sections into a daily or weekly digest.

Usage:
    aggregator.py daily                 # today
    aggregator.py daily 2026-05-15
    aggregator.py weekly                # current ISO week
    aggregator.py weekly 2026-W20

Reads:  $AGENT_QUEUE/digests/raw/<profile>/<date>.md
        $AGENT_QUEUE/digests/raw/<profile>/<week>.md   (weekly sections)
Writes: $AGENT_QUEUE/digests/daily/<date>.md
        $AGENT_QUEUE/digests/weekly/<YYYY-Www>.md

Deterministic: no timestamps, no randomness, no network, no LLM. If a raw
section is missing, the aggregate says so loudly ("<profile> section
missing") instead of silently omitting it.

PyYAML is used only for the weekly county-roster snapshot; if it is not
installed the section says so rather than guessing.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

try:  # production venv has PyYAML; the digest must not fail without it
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]


ROOT = Path(os.environ.get("AGENT_QUEUE", "/root/montanablotter/agent-queue"))
PROFILES = ("ops", "ingest", "dev", "civic")
QUEUE_SUBS = PROFILES + ("new-counties", "red-tier")
VALID_STATUSES = {"green", "yellow", "red", "unknown"}


# ---------------------------------------------------------------------------
# front matter / raw sections
# ---------------------------------------------------------------------------

def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split a leading --- YAML front-matter block. Flat keys only."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return {}, text
    fm: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" in line and not line.startswith((" ", "\t")):
            key, _, value = line.partition(":")
            fm[key.strip()] = value.strip().strip("'\"")
    return fm, "\n".join(lines[end + 1:])


def read_raw(profile: str, key: str) -> Optional[tuple[dict[str, str], str]]:
    path = ROOT / "digests" / "raw" / profile / f"{key}.md"
    if not path.exists():
        return None
    fm, body = split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
    return fm, body


def raw_status(fm: dict[str, str], body: str) -> str:
    status = (fm.get("status") or fm.get("overall") or "").strip().lower()
    if status in VALID_STATUSES:
        return status
    m = re.search(r"\*\*Overall:\s*(RED|YELLOW|GREEN|UNKNOWN)\*\*", body, re.I)
    if m:
        return m.group(1).lower()
    return "unknown"


def clean_body(profile: str, body: str, key: str) -> str:
    """Drop a duplicated leading H1 / Overall line from supervisor-style raws."""
    body = body.strip("\n")
    lines = body.splitlines()
    if lines and lines[0].startswith("# ") and not lines[0].startswith("## "):
        heading = lines[0]
        if key in heading or "Fleet Supervisor" in heading:
            lines = lines[1:]
            while lines and not lines[0].strip():
                lines.pop(0)
            if lines and lines[0].strip().startswith("**Overall:"):
                lines = lines[1:]
                while lines and not lines[0].strip():
                    lines.pop(0)
            body = "\n".join(lines).strip("\n")
    return body


def count_yellow_actions(body: str) -> int:
    m = re.search(
        r"##\s*Yellow-tier actions[^\n]*\n(.*?)(?=\n##\s|\Z)",
        body,
        re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return 0
    chunk = m.group(1).strip()
    if not chunk:
        return 0
    if re.search(r"^\s*[-*]\s*\(none\b", chunk, re.IGNORECASE | re.MULTILINE):
        return 0
    if re.search(r"\bno actions?\b", chunk, re.IGNORECASE):
        return 0
    return sum(1 for line in chunk.splitlines() if line.strip().startswith(("-", "*")))


# ---------------------------------------------------------------------------
# queue items (structured, not parsed prose)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class QueueItem:
    sub: str
    name: str
    path: Path
    tier: str
    status: str
    created: Optional[date]
    age: int
    title: str

    @property
    def relpath(self) -> str:
        return f"agent-queue/{self.sub}/{self.name}"


def parse_item_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def item_title(body: str, name: str) -> str:
    m = re.search(r"^#\s+(.+?)\s*$", body, re.MULTILINE)
    title = m.group(1).strip() if m else name.replace("-", " ").replace("_", " ")
    return " ".join(title.split())[:220]


def list_items(sub: str) -> list[QueueItem]:
    """Open-or-closed item dirs under agent-queue/<sub>/ with an ITEM.md."""
    root = ROOT / sub
    if not root.exists():
        return []
    items: list[QueueItem] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith(("_", ".", "archive")):
            continue
        item_md = entry / "ITEM.md"
        if not item_md.exists():
            continue
        fm, body = split_frontmatter(
            item_md.read_text(encoding="utf-8", errors="replace")
        )
        created = parse_item_date(fm.get("created"))
        items.append(
            QueueItem(
                sub=sub,
                name=entry.name,
                path=entry,
                tier=(fm.get("tier") or "").strip().lower(),
                status=(fm.get("status") or "open").strip().lower(),
                created=created,
                age=0,  # filled by the caller with a reference date
                title=item_title(body, entry.name),
            )
        )
    return items


def open_items(sub: str, today: date) -> list[QueueItem]:
    out = []
    for item in list_items(sub):
        if item.status != "open":
            continue
        age = (today - item.created).days if item.created else 0
        out.append(
            QueueItem(
                sub=item.sub,
                name=item.name,
                path=item.path,
                tier=item.tier,
                status=item.status,
                created=item.created,
                age=age,
                title=item.title,
            )
        )
    return out


def count_drafts(root: Path) -> int:
    """Count markdown files whose front matter says status: draft."""
    if not root.exists():
        return 0
    count = 0
    for path in root.rglob("*.md"):
        if not path.is_file():
            continue
        fm, _ = split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
        if (fm.get("status") or "").strip().lower() == "draft":
            count += 1
    return count


def outreach_drafts(root: Path) -> list[tuple[str, str]]:
    """(recipient, title) for outreach drafts under root, in path order."""
    drafts: list[tuple[str, str]] = []
    if not root.exists():
        return drafts
    for path in sorted(root.rglob("*.md")):
        if not path.is_file():
            continue
        fm, body = split_frontmatter(
            path.read_text(encoding="utf-8", errors="replace")
        )
        if (fm.get("status") or "").strip().lower() != "draft":
            continue
        recipient = (fm.get("recipient") or "").strip()
        if not recipient:
            m = re.search(r"^\*\*Recipient:\*\*\s*(.+?)\s*$", body, re.MULTILINE)
            if m:
                recipient = m.group(1).strip()
        title_match = re.search(r"^#\s+(.+?)\s*$", body, re.MULTILINE)
        title = (
            " ".join(title_match.group(1).split())
            if title_match
            else path.stem.replace("-", " ").replace("_", " ")
        )
        drafts.append((recipient or "(no recipient)", title))
    return drafts


# ---------------------------------------------------------------------------
# daily aggregate
# ---------------------------------------------------------------------------

def overall_status(statuses: Iterable[str]) -> str:
    values = [s.upper() for s in statuses if s]
    if "RED" in values:
        return "RED"
    if "YELLOW" in values:
        return "YELLOW"
    if "MISSING" in values:
        # An absent section is not a green light, but it is not a firing either.
        return "YELLOW"
    if values and all(v == "GREEN" for v in values):
        return "GREEN"
    return "UNKNOWN"


def parse_daily(text: str) -> dict[str, Any]:
    def int_or_none(pattern: str) -> Optional[int]:
        m = re.search(pattern, text, re.IGNORECASE)
        return int(m.group(1)) if m else None

    statuses: dict[str, str] = {}
    for profile in PROFILES:
        m = re.search(
            rf"^## {re.escape(profile)} — (\w+)\s*$", text, re.MULTILINE
        )
        statuses[profile] = m.group(1).upper() if m else "MISSING"
    return {
        "open": int_or_none(r"Open queue items:\s*(\d+)"),
        "yellow": int_or_none(r"Yellow actions \(24h\):\s*(\d+)"),
        "statuses": statuses,
    }


def build_action_items(
    day_str: str,
    statuses: dict[str, str],
    items_by_sub: dict[str, list[QueueItem]],
) -> list[str]:
    items: list[str] = []
    for profile in PROFILES:
        if statuses[profile] == "missing":
            items.append(
                f"No raw section for {profile} on {day_str} — the {profile} "
                f"profile did not write one (or its run failed); investigate "
                f"before relying on this digest."
            )

    def add(item: QueueItem, verb: str) -> None:
        when: list[str] = []
        if item.created:
            when.append(f"opened {item.created:%Y-%m-%d}")
        if item.age > 0:
            when.append(f"{item.age}d old")
        text = f"{verb} `{item.relpath}/`"
        if when:
            text += f" ({', '.join(when)})"
        if item.tier == "red":
            text += " — requires your explicit approval"
        if item.title:
            text += f" — {item.title}"
        items.append(text)

    # Red-tier items anywhere are always worth Jon's eyes.
    for sub in QUEUE_SUBS:
        for item in items_by_sub.get(sub, []):
            if item.status == "open" and item.tier == "red":
                add(item, "Review red-tier proposal")

    # New yellow items get a look; aged ones get dispositioned. Items 1–7d
    # old were in the previous digest, so they are summarized, not re-listed.
    recent_yellow: list[QueueItem] = []
    aged_yellow: list[QueueItem] = []
    for profile in PROFILES + ("new-counties",):
        for item in items_by_sub.get(profile, []):
            if item.status != "open" or item.tier != "yellow":
                continue
            if item.age == 0:
                recent_yellow.append(item)
            elif item.age > 7:
                aged_yellow.append(item)
    for item in recent_yellow:
        add(item, "Review")
    for item in aged_yellow:
        add(item, "Disposition")

    note_count = sum(
        1
        for profile in PROFILES + ("new-counties",)
        for item in items_by_sub.get(profile, [])
        if item.status == "open"
        and item.tier == "yellow"
        and 0 < item.age <= 7
    )
    if note_count:
        items.append(
            f"Note: {note_count} other yellow item(s) aged 1–7d remain open "
            f"and are listed in the profile sections above."
        )

    # de-duplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def build_trend(day_str: str, current: dict[str, Any]) -> list[str]:
    today = date.fromisoformat(day_str)
    days = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    rows: list[Optional[dict[str, Any]]] = []
    for day in days:
        if day == day_str:
            rows.append(current)
            continue
        path = ROOT / "digests" / "daily" / f"{day}.md"
        if path.exists():
            rows.append(parse_daily(path.read_text(encoding="utf-8", errors="replace")))
        else:
            rows.append(None)

    if sum(row is not None for row in rows) < 2:
        return [
            "- Not enough history for a 7-day trend "
            f"({sum(row is not None for row in rows)} daily digest(s) available)."
        ]

    def sequence(getter) -> str:
        return " → ".join(
            getter(row) if row is not None else "—" for row in rows
        )

    return [
        "- Open queue items (oldest → today): "
        + sequence(lambda r: str(r["open"]) if r and r["open"] is not None else "—"),
        "- Yellow actions (24h) (oldest → today): "
        + sequence(lambda r: str(r["yellow"]) if r and r["yellow"] is not None else "—"),
        "- Status by profile (oldest → today): "
        + "; ".join(
            f"{profile} "
            + " → ".join(
                (row["statuses"].get(profile, "MISSING") if row else "—")
                for row in rows
            )
            for profile in PROFILES
        ),
    ]


def build_daily(day_str: str) -> Path:
    today = date.fromisoformat(day_str)
    raws: dict[str, Optional[tuple[dict[str, str], str]]] = {}
    statuses: dict[str, str] = {}
    bodies: dict[str, Optional[str]] = {}

    for profile in PROFILES:
        raw = read_raw(profile, day_str)
        raws[profile] = raw
        if raw is None:
            statuses[profile] = "missing"
            bodies[profile] = None
        else:
            fm, body = raw
            statuses[profile] = raw_status(fm, body)
            bodies[profile] = clean_body(profile, body, day_str)

    items_by_sub = {sub: open_items(sub, today) for sub in QUEUE_SUBS}
    total_open = sum(
        len(items_by_sub[sub]) for sub in PROFILES + ("new-counties",)
    )
    red_open = sum(
        1
        for sub in QUEUE_SUBS
        for item in items_by_sub[sub]
        if item.tier == "red"
    )
    yellow_total = sum(
        count_yellow_actions(bodies[p] or "")
        for p in PROFILES
        if bodies[p] is not None
    )
    overall = overall_status(statuses.values())
    current = {
        "open": total_open,
        "yellow": yellow_total,
        "statuses": {p: statuses[p].upper() for p in PROFILES},
    }

    out = [
        f"# Montana Blotter — Daily Digest — {day_str}",
        "",
        f"**Overall: {overall}** • Open queue items: {total_open}"
        f" • Yellow actions (24h): {yellow_total}"
        f" • Red-tier proposals open: {red_open}",
        "",
    ]
    missing = [p for p in PROFILES if statuses[p] == "missing"]
    if missing:
        who = "that profile did not write a section for this date" if len(missing) == 1 \
            else "those profiles did not write sections for this date"
        out.append(f"Missing raw sections: {', '.join(missing)} — {who}.")
        out.append("")

    for profile in PROFILES:
        out.append(f"## {profile} — {statuses[profile].upper()}")
        if bodies[profile] is None:
            out.append("")
            out.append(
                f"{profile} section missing — no raw section for {day_str}. "
                f"The {profile} profile did not write one (or its run failed); "
                f"check the digest cron before relying on this section."
            )
        else:
            out.append("")
            out.append(bodies[profile])
        out.append("")

    out.append("## Action items for Jon")
    action_items = build_action_items(day_str, statuses, items_by_sub)
    if action_items:
        for number, item in enumerate(action_items, start=1):
            out.append(f"{number}. {item}")
    else:
        out.append("1. (none) — nothing today is waiting on Jon from the queues.")
    out.append("")

    out.append("## 7-day trend")
    out.extend(build_trend(day_str, current))
    out.append("")

    out_path = ROOT / "digests" / "daily" / f"{day_str}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(out), encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# weekly aggregate
# ---------------------------------------------------------------------------

def _parse_roster_ts(value: Any) -> Optional[date]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"null", "none", "~"}:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def build_roster_snapshot(today: date) -> list[str]:
    path = ROOT / "civic" / "_roster.yaml"
    if yaml is None:
        return [
            "_Roster snapshot unavailable: PyYAML is not installed in this "
            "environment._"
        ]
    if not path.exists():
        return [f"_Roster snapshot unavailable: {path} does not exist._"]

    try:
        roster = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return ["_Roster snapshot unavailable: _roster.yaml could not be parsed._"]

    counties = roster.get("counties") or {}
    on_schedule: list[str] = []
    drifting: list[str] = []
    silent: list[str] = []
    targets: list[str] = []
    for name, county in counties.items():
        if not isinstance(county, dict):
            continue
        contacts = county.get("contacts") or []
        if not contacts:
            targets.append(name)

        successes = [
            ts
            for ts in (
                _parse_roster_ts((source or {}).get("last_success_at"))
                for source in (county.get("sources") or [])
                if isinstance(source, dict)
            )
            if ts is not None
        ]
        newest = max(successes) if successes else None
        age = (today - newest).days if newest else None
        if age is None or age > 30:
            silent.append(name)
        elif age <= 7:
            on_schedule.append(name)
        else:
            drifting.append(name)

    def show(items: list[str]) -> str:
        return ", ".join(f"`{name}`" for name in items) if items else "(none)"

    return [
        f"_Source: `agent-queue/civic/_roster.yaml` "
        f"(last reviewed {roster.get('last_reviewed', 'unknown')}). "
        f"Feed recency uses each county's recorded source "
        f"`last_success_at`; this is a snapshot, not a live probe._",
        f"- Cooperating, on schedule: {len(on_schedule)} — {show(on_schedule)}",
        f"- Cooperating, drifting (8–30d): {len(drifting)} — {show(drifting)}",
        f"- Silent / unknown (>30d or no recorded success): {len(silent)} — {show(silent)}",
        f"- New outreach targets (no contacts on file): {len(targets)} — {show(targets)}",
    ]


def build_weekly(week_str: str) -> Path:
    try:
        year, week = week_str.split("-W")
        monday = datetime.strptime(
            f"{year}-W{week}-1", "%G-W%V-%u"
        ).date()
    except ValueError:
        sys.exit(f"Bad week format: {week_str} (expected YYYY-Www)")

    days = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
    daily_rows: list[Optional[dict[str, Any]]] = []
    for day in days:
        path = ROOT / "digests" / "daily" / f"{day}.md"
        daily_rows.append(
            parse_daily(path.read_text(encoding="utf-8", errors="replace"))
            if path.exists()
            else None
        )
    present = sum(row is not None for row in daily_rows)

    today = date.today()
    today_iso = today.isoformat()
    past_pairs = [
        (day, row) for day, row in zip(days, daily_rows) if day <= today_iso
    ]
    past_rows = [row for _, row in past_pairs]

    items_by_sub = {sub: open_items(sub, today) for sub in QUEUE_SUBS}
    total_open = sum(
        len(items_by_sub[sub]) for sub in PROFILES + ("new-counties",)
    )
    red_open = sum(
        1
        for sub in QUEUE_SUBS
        for item in items_by_sub[sub]
        if item.tier == "red"
    )

    week_statuses: list[str] = []
    for row in past_rows:
        if row is None:
            week_statuses.extend("MISSING" for _ in PROFILES)
        else:
            week_statuses.extend(row["statuses"].values())
    overall = overall_status(week_statuses) if week_statuses else "UNKNOWN"

    out = [
        f"# Montana Blotter — Weekly Digest — Week {week_str}"
        f" ({days[0]}–{days[-1]})",
        "",
        f"**Overall: {overall}** • Open queue items: {total_open} (current)"
        f" • Red-tier proposals open: {red_open} (current)"
        f" • Daily digests present: {present}/7",
        "",
        "## Daily digests",
    ]
    for day, row in zip(days, daily_rows):
        if day > today_iso:
            out.append(f"- … {day} — future (not yet due)")
        elif row is None:
            out.append(f"- ✗ {day} — no daily digest")
        else:
            status_text = ", ".join(
                f"{p} {row['statuses'].get(p, 'MISSING')}" for p in PROFILES
            )
            out.append(
                f"- ✓ {day} — {status_text} — "
                f"{row['open'] if row['open'] is not None else '?'} open"
            )
    out.append("")

    out.append("## Per-profile week")
    for profile in PROFILES:
        raw = read_raw(profile, week_str)
        status = "MISSING"
        if raw is not None:
            fm, body = raw
            status = raw_status(fm, body).upper()
        elif any(row is not None for row in past_rows):
            # worst status across the days so far this week
            ranks = {
                row["statuses"].get(profile, "MISSING")
                for row in past_rows
                if row is not None
            }
            if "RED" in ranks:
                status = "RED"
            elif "YELLOW" in ranks:
                status = "YELLOW"
            elif "MISSING" in ranks:
                status = "YELLOW"
            else:
                status = "GREEN"
        out.append(f"### {profile} — {status}")
        out.append("")
        if raw is not None:
            out.append(clean_body(profile, raw[1], week_str))
        else:
            out.append(
                "_No weekly raw section; rollup from the daily digests so "
                "far this week._"
            )
            out.append("")
            if past_pairs:
                for day, row in past_pairs:
                    value = (
                        row["statuses"].get(profile, "MISSING")
                        if row is not None
                        else "MISSING"
                    )
                    out.append(f"- {day}: {value}")
            else:
                out.append("- (no daily digests yet this week)")
        out.append("")

    out.append(
        "_Queue and roster sections are snapshots taken at generation time. "
        "The fleet does not store per-day queue or roster history, so a past "
        "week's review can include items created after that week._"
    )
    out.append("")

    out.append("## Dev queue review")
    dev_items = [
        item
        for item in items_by_sub.get("dev", [])
        if item.status == "open" and item.tier in ("red", "yellow")
    ]
    dev_red = sum(1 for item in dev_items if item.tier == "red")
    out.append(f"- Open dev items: {len(dev_items)} (red: {dev_red})")
    for item in sorted(dev_items, key=lambda i: (i.tier != "red", i.age, i.name)):
        out.append(
            f"  - `{item.relpath}/` — {item.tier.upper()}, {item.age}d old — "
            f"{item.title}"
        )
    out.append(
        "- Dependency advisories noted (no action taken): no separate advisory "
        "list is stored in the queue; see the dev profile section above."
    )
    out.append(
        "- Coverage gaps drafted as new tests: no separate queue field; see "
        "the dev profile section above."
    )
    out.append("")

    out.append("## Civic queue review")
    civic_items = [
        item
        for item in items_by_sub.get("civic", [])
        if item.status == "open" and item.tier in ("red", "yellow")
    ]
    civic_red = sum(1 for item in civic_items if item.tier == "red")
    out.append(f"- Open civic items: {len(civic_items)} (red: {civic_red})")
    for item in sorted(civic_items, key=lambda i: (i.tier != "red", i.age, i.name)):
        out.append(
            f"  - `{item.relpath}/` — {item.tier.upper()}, {item.age}d old — "
            f"{item.title}"
        )
    drafts = outreach_drafts(ROOT / "civic")
    out.append(
        f"- Outreach drafts ready for send-or-discard: {len(drafts)} in "
        f"`agent-queue/civic`"
    )
    for recipient, title in drafts[:20]:
        out.append(f"  - {recipient} — {title}")
    if len(drafts) > 20:
        out.append(f"  - ... and {len(drafts) - 20} more")
    ops_batch = count_drafts(ROOT / "ops" / "police-blotter-outreach")
    if ops_batch:
        out.append(
            f"- Separate ops outreach batch: {ops_batch} drafts in "
            "`agent-queue/ops/police-blotter-outreach`."
        )
    out.append(
        "- Roster changes: no previous roster snapshot is stored, so no diff "
        "is possible; the snapshot below is the current state."
    )
    out.append("")

    out.append("## County roster snapshot")
    out.extend(build_roster_snapshot(today))
    out.append("")

    out.append("## Promotion candidates")
    out.append(
        "- None identified from available data. The fleet does not record "
        "per-workflow run counts, so the “≥10 runs with zero issues” test "
        "cannot be evaluated; candidates can be proposed from Yellow-tier "
        "items or log evidence."
    )
    out.append("")

    out.append("## Action items for Jon")
    action_items: list[str] = []
    for day, row in past_pairs:
        if row is None:
            action_items.append(
                f"No daily digest for {day} — the profile run or aggregator "
                f"may have failed; investigate before relying on the week."
            )

    def add_weekly(item: QueueItem, verb: str) -> None:
        when = (
            f"opened {item.created:%Y-%m-%d}" if item.created and item.age == 0
            else f"aged {item.age}d"
        )
        text = f"{verb} `{item.relpath}/` ({when})"
        if item.tier == "red":
            text += " — requires your explicit approval"
        if item.title:
            text += f" — {item.title}"
        action_items.append(text + ".")

    for sub in QUEUE_SUBS:
        for item in items_by_sub.get(sub, []):
            if item.status == "open" and item.tier == "red":
                add_weekly(item, "Review red-tier proposal")
    for profile in PROFILES:
        for item in items_by_sub.get(profile, []):
            if item.status == "open" and item.tier == "yellow" and item.age > 7:
                add_weekly(item, "Disposition")

    if not any(not line.startswith("(none)") for line in action_items):
        action_items.insert(
            0,
            "(none) — no aged items, red-tier proposals, or missing daily "
            "digests this week.",
        )
    action_items.append("Confirm or revise next week's outreach plan.")
    for index, item in enumerate(action_items, start=1):
        out.append(f"{index}. {item}")
    out.append("")

    out_path = ROOT / "digests" / "weekly" / f"{week_str}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(out), encoding="utf-8")
    return out_path


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit("Usage: aggregator.py daily|weekly [date|YYYY-Www]")
    mode = sys.argv[1]
    if mode == "daily":
        day = sys.argv[2] if len(sys.argv) > 2 else date.today().isoformat()
        print(build_daily(day))
    elif mode == "weekly":
        week = sys.argv[2] if len(sys.argv) > 2 else date.today().strftime("%G-W%V")
        print(build_weekly(week))
    else:
        sys.exit(f"Unknown mode: {mode}")


if __name__ == "__main__":
    main()