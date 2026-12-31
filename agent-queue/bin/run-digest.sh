#!/usr/bin/env bash
set -euo pipefail
# The profile wrappers live in ~/.local/bin; cron does not load a login shell,
# so put them on PATH explicitly.
export PATH="/opt/montanablotter/venv/bin:/home/ubuntu/.local/bin:/root/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
export AGENT_QUEUE="${AGENT_QUEUE:-/opt/montanablotter/agent-queue}"

# Drive the digest cycle:
#   1. Ask each profile to write its raw section
#   2. Run the aggregator
#   3. Optionally pipe the result through a delivery command
#
# Usage:
#   run-digest.sh daily [YYYY-MM-DD]     # default: today
#   run-digest.sh weekly [YYYY-Www]      # default: current ISO week
#
# Configure delivery via env:
#   DIGEST_DELIVERY_CMD='mail -s "Montana Blotter daily" you@example.com'
#   DIGEST_DELIVERY_CMD='curl -sS -X POST -H "Content-Type: text/markdown" --data-binary @- $SLACK_WEBHOOK'
# If unset, the digest is delivered through the wired email channel.

SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"
MODE="${1:-daily}"
DATE_ARG="${2:-}"
TODAY="$(date +%F)"
WEEK="$(date +%G-W%V)"

case "$MODE" in
    daily)
        STAMP="${DATE_ARG:-$TODAY}"
        PROMPT_KIND="daily raw digest section"
        ;;
    weekly)
        STAMP="${DATE_ARG:-$WEEK}"
        PROMPT_KIND="weekly raw digest section"
        ;;
    *)
        echo "Usage: $0 daily|weekly [YYYY-MM-DD|YYYY-Www]" >&2
        exit 1
        ;;
esac

mkdir -p "$AGENT_QUEUE/digests/raw"/{ops,ingest,dev,civic}

# Per-profile brief. The profile's own SOUL.md is the generic Hermes default,
# so the role, schema and read-only rules live here in the prompt.
profile_prompt() {
    local profile="$1" out="$2"
    case "$profile" in
        blotter-ops)
            cat <<EOF
You are blotter-ops, infrastructure and site health for Montana Blotter.
Read /opt/montanablotter/MISSION.md first for tier boundaries. The live tree is /opt/montanablotter (old /root paths in docs are stale).
Check, using read-only commands: public site HTTP status/latency (curl); systemd status and 24h restart counts for montanablotter and nginx; disk usage/free on / and /root; TLS days remaining for the site cert; newest blotter.db backup and age plus the 7-day rolling chain if present; cron/job-runner failures or stale scheduled jobs; open agent-queue counts by profile, aged >7d, and red-tier open.
Write your $PROMPT_KIND to $out per the schema in /opt/montanablotter/agent-queue/digests/README.md (front matter: profile, date, generated_at, status; then Health, Findings, Yellow-tier actions, Red-tier proposals, New queue items, Resolved since last run, For Jon).
Use only Green-tier observation. Do not take any action beyond writing this single file: no restarts, no config edits, no DB writes, no queue items, no messages.
Report only what you observed. If a check cannot be run, write "not checked: <reason>" — never invent a number or status. Keep it under one screen.
Reply only with the path you wrote.
EOF
            ;;
        blotter-ingest)
            cat <<EOF
You are blotter-ingest, the ingestion pipeline for Montana Blotter.
Read /opt/montanablotter/MISSION.md first for tier boundaries. The live tree is /opt/montanablotter (old /root paths in docs are stale); the database is /opt/montanablotter/blotter.db.
Check, using read-only queries/commands, in this order and with at most ~10 tool calls total: (1) email worker last successful run and age vs its cron window; (2) one aggregate query for county ingest coverage in the trailing 72h — count on schedule and list any county silent >72h with last successful ingest; (3) stuck PDFs in uploads/ older than 6h (count, oldest 5 with size/source); (4) parser success rate trailing 7d overall and per county (flag <95%); (5) job runner/queue depth if visible. Do not run per-county loops or full table scans; aggregate in SQL.
Write your $PROMPT_KIND to $out per the schema in /opt/montanablotter/agent-queue/digests/README.md (front matter: profile, date, generated_at, status; then Pipeline health, Findings, Yellow-tier actions, Red-tier proposals, New queue items, Resolved since last run, For Jon).
Use only Green-tier observation. Do not take any action beyond writing this single file: no re-queues, retries, parser changes, DB writes, or messages.
Report only what you observed. If a check cannot be run, write "not checked: <reason>" — never invent a count, rate, or county status. Keep it under one screen.
Reply only with the path you wrote.
EOF
            ;;
        blotter-dev)
            cat <<EOF
You are blotter-dev, code/parser health for Montana Blotter.
Read /opt/montanablotter/MISSION.md first for tier boundaries. The live tree is /opt/montanablotter.
Check, using read-only commands: open draft PRs and their ages; dependency advisories for requirements.txt against upstream (notes only, do not update); test/lint status of the repo (read-only test run is fine); coverage delta vs last week if you can compute it; any format-drift or queue items in /opt/montanablotter/agent-queue/dev and /new-counties that need attention.
Write your $PROMPT_KIND to $out per the schema in /opt/montanablotter/agent-queue/digests/README.md (front matter: profile, date, generated_at, status; then a health section, Findings, Yellow-tier actions, Red-tier proposals, New queue items, Resolved since last run, For Jon — adapt names to dev: draft PRs, advisories, coverage, lint/test).
Use only Green-tier observation. Do not take any action beyond writing this single file: no branch/commit/PR, no dependency changes, no deploys, no messages.
Report only what you observed. If a check cannot be run, write "not checked: <reason>" — never invent a PR count, advisory, or coverage number. Keep it under one screen.
Reply only with the path you wrote.
EOF
            ;;
        blotter-civic)
            cat <<EOF
You are blotter-civic, outreach/roster/press for Montana Blotter.
Read /opt/montanablotter/MISSION.md first for tier boundaries. The live tree is /opt/montanablotter.
Check, using read-only commands: outreach drafts pending send in /opt/montanablotter/agent-queue/civic (count, ages, which counties); county feeds silent >7d from the ingest/state data if visible; press mentions of Montana Blotter (news search/public pages, summarize only); roster changes (new/updated contacts) if a roster file exists; any civic queue items needing a decision.
Write your $PROMPT_KIND to $out per the schema in /opt/montanablotter/agent-queue/digests/README.md (front matter: profile, date, generated_at, status; then an outreach/relationships section, Findings, Yellow-tier actions, Red-tier proposals, New queue items, Resolved since last run, For Jon — adapt names to civic: drafts, silent feeds, press, roster).
Use only Green-tier observation. Do not take any action beyond writing this single file: no emails sent, no outreach messages, no roster edits, no messages.
Report only what you observed. If a check cannot be run, write "not checked: <reason>" — never invent a draft count, silent-feed list, or press item. Keep it under one screen.
Reply only with the path you wrote.
EOF
            ;;
        *)
            echo "Unknown profile: $profile" >&2
            return 1
            ;;
    esac
}

# Step 1 — trigger each profile (skip a complete section if one already exists).
for PROFILE in blotter-ops blotter-ingest blotter-dev blotter-civic; do
    SHORT="${PROFILE#blotter-}"
    OUT="$AGENT_QUEUE/digests/raw/$SHORT/$STAMP.md"
    PROMPT="$(profile_prompt "$PROFILE" "$OUT")"

    if [ "${SKIP_EXISTING:-1}" = "1" ] && [ -f "$OUT" ] \
        && grep -q '^profile:' "$OUT" 2>/dev/null && grep -q '^status:' "$OUT" 2>/dev/null; then
        echo "[$(date +%T)] skip $PROFILE (section exists)"
        continue
    fi

    echo "[$(date +%T)] triggering $PROFILE -> $OUT"
    LOG="$(mktemp)"
    # Per-profile budget: dev runs the repo test suite (internal cap 540s) plus
    # advisory/PR checks, so it needs a longer window than the other three.
    case "$PROFILE" in
        blotter-dev) PROFILE_T="${DEV_PROFILE_TIMEOUT:-1200}" ;;
        *)           PROFILE_T="${PROFILE_TIMEOUT:-420}" ;;
    esac
    if timeout "$PROFILE_T" "$PROFILE" chat -q "$PROMPT" >"$LOG" 2>&1; then
        if grep -q '^profile:' "$OUT" 2>/dev/null && grep -q '^status:' "$OUT" 2>/dev/null; then
            echo "[$(date +%T)] OK $PROFILE"
        else
            echo "[$(date +%T)] WARN: $PROFILE exited 0 but $OUT lacks front matter; discarding" >&2
            rm -f "$OUT"
        fi
    else
        RC=$?
        echo "[$(date +%T)] WARN: $PROFILE failed (rc=$RC); aggregator will mark missing" >&2
        # Never leave a half-written section behind: the aggregate should say missing, not partial.
        if [ -f "$OUT" ] && ! grep -q '^profile:' "$OUT" 2>/dev/null; then rm -f "$OUT"; fi
    fi
    rm -f "$LOG"
done

# Step 2 — small settle, then aggregate.
sleep 5
DIGEST_PATH="$(/opt/montanablotter/venv/bin/python3 "$SCRIPT_DIR/aggregator.py" "$MODE" "$STAMP")"
echo "[$(date +%T)] aggregated → $DIGEST_PATH"

# Step 3 — delivery. Prefer an explicit DIGEST_DELIVERY_CMD; otherwise fall
# back to the wired email channel so digests never accumulate unread on disk.
if [[ -n "${DIGEST_DELIVERY_CMD:-}" ]]; then
    echo "[$(date +%T)] delivering via DIGEST_DELIVERY_CMD"
    eval "$DIGEST_DELIVERY_CMD" < "$DIGEST_PATH"
else
    echo "[$(date +%T)] delivering via wired email channel"
    /opt/montanablotter/venv/bin/python3 "$SCRIPT_DIR/deliver-digest.py" "$MODE" < "$DIGEST_PATH"
fi