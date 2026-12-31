"""
kanban_push.py — Bridge between agent-queue/ work items and the Hermes kanban board.

Reads open work items written by daily_planner.py (both .md item files and
*/ITEM.md cards) and pushes them as kanban tasks via `hermes kanban create`.
Idempotency keys prevent duplicates on re-runs.  Should run every 15 minutes;
the gateway dispatcher (embedded in hermes-gateway) picks up ready tasks.

Red-tier cards are skipped deliberately: they need Jon's explicit approval
before an agent executes them.

Cron (add to crontab.txt):
  */15 * * * * /usr/bin/flock -n /tmp/kanban-push.lock \
      /opt/montanablotter/venv/bin/python3 \
      /opt/montanablotter/services/agents/kanban_push.py \
      >> /opt/montanablotter/logs/kanban_push.log 2>&1
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

QUEUE_ROOT = Path(os.getenv("AGENT_QUEUE", "/opt/montanablotter/agent-queue"))
HERMES = Path(os.getenv("HERMES_BIN", "/home/ubuntu/.local/bin/hermes"))
ASSIGNEE = os.getenv("KANBAN_ASSIGNEE", "default")

PRIORITY_MAP = {"high": 10, "med": 5, "low": 1}
TIER_PRIORITY_BOOST = {"red": 15, "yellow": 5, "green": 0}


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split YAML-ish frontmatter from body. Returns (fields, body)."""
    if not text.startswith("---\n"):
        return {}, text
    parts = text.split("---\n", 2)
    if len(parts) < 3:
        return {}, text
    fields: dict[str, str] = {}
    for line in parts[1].splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            fields[k.strip()] = v.strip().strip("\"'")
    return fields, parts[2].strip()


def _title(fm: dict, body: str, fallback: str) -> str:
    """Use an explicit title, an H1, or the first real line of the body."""
    if fm.get("title"):
        return fm["title"]
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
        if s and not s.startswith("---") and not s.startswith("|"):
            return s[:100]
    return fallback


def _push(path: Path, key: str, title: str, body: str, status: str, priority: str, tier: str) -> bool:
    if status != "open":
        print(f"  skip {path} — status={status}")
        return False
    if tier == "red":
        print(f"  skip {path} — red tier needs Jon approval")
        return False

    priority_value = PRIORITY_MAP.get(priority, 5) + TIER_PRIORITY_BOOST.get(tier, 0)
    cmd = [
        str(HERMES), "kanban", "create", title,
        "--assignee", ASSIGNEE,
        "--body", body,
        "--priority", str(priority_value),
        "--max-runtime", "90m",
        "--idempotency-key", key,
        "--created-by", "daily_planner",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  ERROR creating task for {path.name}: {result.stderr.strip()}", file=sys.stderr)
        return False

    task_id = result.stdout.strip()
    print(f"  ✓ {ASSIGNEE} — {title[:70]} [{task_id}]")
    return True


def _push_md(md_path: Path) -> bool:
    text = md_path.read_text(encoding="utf-8")
    fm, body = _parse_frontmatter(text)
    title = _title(fm, body, md_path.stem.replace("-", " ").title())
    return _push(
        md_path, md_path.stem, title, body,
        fm.get("status", "open"), fm.get("priority", "med"), fm.get("tier", "green"),
    )


def _push_item(item_dir: Path) -> bool:
    md_path = item_dir / "ITEM.md"
    text = md_path.read_text(encoding="utf-8")
    fm, body = _parse_frontmatter(text)
    title = _title(fm, body, item_dir.name.replace("-", " ").title())
    # Keep the full card (frontmatter + body) so the worker sees the key,
    # tier, disposition and any linked files.
    return _push(
        item_dir, item_dir.name, title, text.strip(),
        fm.get("status", "open"), fm.get("priority", "med"), fm.get("tier", "green"),
    )


def run() -> None:
    if not HERMES.exists():
        print(f"[kanban_push] ERROR: hermes not found at {HERMES}", file=sys.stderr)
        sys.exit(1)

    pushed = skipped = 0
    seen: set[str] = set()

    for queue_dir in sorted(p for p in QUEUE_ROOT.iterdir() if p.is_dir()):
        if queue_dir.name.startswith(("_", ".")) or queue_dir.name == "archive":
            continue

        for md_path in sorted(queue_dir.glob("*.md")):
            if md_path.name.startswith("_"):
                continue
            if md_path.stem in seen:
                continue
            seen.add(md_path.stem)
            if _push_md(md_path):
                pushed += 1
            else:
                skipped += 1

        for item_dir in sorted(
            p for p in queue_dir.iterdir()
            if p.is_dir() and p.name != "archive" and (p / "ITEM.md").exists()
        ):
            if item_dir.name in seen:
                continue
            seen.add(item_dir.name)
            if _push_item(item_dir):
                pushed += 1
            else:
                skipped += 1

    print(f"[kanban_push] done — {pushed} pushed, {skipped} skipped/already-exists")


if __name__ == "__main__":
    run()