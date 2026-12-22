#!/usr/bin/env bash
# tmp_cleanup.sh — age-based cleanup of stale regular files in /tmp.
#
# Deletes files older than TMP_CLEAN_AGE_HOURS (default 2) that are:
#   * regular files (never sockets, FIFOs, devices or directories),
#   * owned by the invoking user (respect /tmp's sticky bit),
#   * not currently open by any process (fuser),
#   * not on the PROTECT list,
#   * not symlinks (find -type f already excludes them).
#
# Safe to run hourly from cron. Set TMP_CLEAN_DRY_RUN=1 to list without
# deleting; TMP_CLEAN_ROOT overrides the root (used by tests).
set -euo pipefail

ROOT=${TMP_CLEAN_ROOT:-/tmp}
AGE_HOURS=${TMP_CLEAN_AGE_HOURS:-2}
if [ -d /opt/montanablotter/logs ]; then
  LOG=${TMP_CLEAN_LOG:-/opt/montanablotter/logs/tmp_cleanup.log}
else
  LOG=${TMP_CLEAN_LOG:-/home/ubuntu/tmp/agents/stability/logs/tmp-cleanup.log}
fi
DRY_RUN=${TMP_CLEAN_DRY_RUN:-0}
MIN_AGE_MIN=$((AGE_HOURS * 60))

# Never delete these, even if old and unopened. Add app-specific live paths here.
# Empty by default: fuser below is the authoritative "in use" check.
PROTECT_RE=${TMP_CLEAN_PROTECT_RE:-}

mkdir -p "$(dirname "$LOG")"
log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG" 2>/dev/null || true; }

if [ ! -d "$ROOT" ]; then
  echo "tmp_cleanup: root $ROOT does not exist" >&2
  exit 2
fi

deleted=0
kept_open=0
kept_protected=0
skipped=0

while IFS= read -r -d '' f; do
  base=$(basename -- "$f")
  if [ -n "$PROTECT_RE" ] && [[ $base =~ $PROTECT_RE ]]; then
    kept_protected=$((kept_protected + 1))
    continue
  fi
  # Skip anything a process still holds open (DBs, locks, sockets-as-files).
  # NB: fuser has no '--' end-of-options support; absolute paths can't start
  # with '-', so pass the path directly.
  if fuser -s "$f" 2>/dev/null; then
    kept_open=$((kept_open + 1))
    continue
  fi
  if [ "$DRY_RUN" = "1" ]; then
    printf 'would delete %s\n' "$f"
    deleted=$((deleted + 1))
    continue
  fi
  if rm -f -- "$f"; then
    deleted=$((deleted + 1))
    printf 'deleted %s\n' "$f" >>"$LOG"
  else
    skipped=$((skipped + 1))
    printf 'failed to delete %s\n' "$f" >>"$LOG"
  fi
done < <(find "$ROOT" -maxdepth 1 -type f -mmin "+$MIN_AGE_MIN" -user "$(id -u)" -print0 2>/dev/null)

# Keep the log bounded.
if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 1048576 ]; then
  tail -n 2000 "$LOG" >"$LOG.tmp" && mv -f "$LOG.tmp" "$LOG"
fi

summary="tmp_cleanup root=$ROOT age=${AGE_HOURS}h deleted=$deleted kept_open=$kept_open kept_protected=$kept_protected skipped=$skipped dry_run=$DRY_RUN"
echo "$summary"
log "$summary"
[ "$skipped" -eq 0 ] || exit 1