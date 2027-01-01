#!/usr/bin/env bash
# tmp_cleanup_root.sh — reclaim abandoned Chromium/Playwright profile dirs from
# root-only /tmp scratch (notably /tmp/snap-private-tmp/snap.chromium/tmp).
#
# Root cause this addresses: /tmp is a 3.9G tmpfs (RAM). Every Chromium/Playwright
# run makes a private profile under
#   /tmp/snap-private-tmp/snap.chromium/tmp/org.chromium.Chromium.<rand>/
#   or .../playwright_chromiumdev_profile-<rand>/
# When a run is killed (OOM, timeout, crash) or exits uncleanly, the profile is
# left behind and never reclaimed. At 80% of /tmp the box cannot start a browser;
# at 100% every write fails with "Disk quota exceeded". A 2026-11-16 cleanup found
# 1362 such dirs (1.6 GB); later runs reached 3.2 GB.
#
# Why the old script never reclaimed: its guard was
#   pgrep -f 'chromium|playwright'
# and the script's own path contains "playwright", so pgrep matched the script
# itself and it exited "skipped" on every run. This version identifies browsers
# by /proc/<pid>/exe (chrome/chromium/headless_shell), so its own name cannot match.
#
# Safety rules (all enforced):
#   * only directories matching Chromium/Playwright profile patterns, directly
#     inside the configured roots (no recursion, no symlink following);
#   * only older than TMP_CLEAN_AGE_HOURS (default 2h) by directory mtime;
#   * never if the profile has a SingletonLock (live browser session);
#   * never if any process has a file or cwd inside it (scans /proc/*/fd and
#     /proc/*/cwd — complete when run as root, partial when unprivileged);
#   * never if any Chrome/Chromium/headless_shell process is running
#     (TMP_CLEAN_FORCE=1 overrides the process check; per-profile checks still apply);
#   * dry run with TMP_CLEAN_DRY_RUN=1.
#
# Install (root crontab — hourly to stay ahead of bursty ingest, plus a daily run):
#   7 * * * * /opt/montanablotter/scripts/ops/tmp_cleanup_root.sh
#   30 4 * * * /opt/montanablotter/scripts/ops/tmp_cleanup_root.sh
# Report only (works unprivileged, tells you when root is needed):
#   tmp_cleanup_root.sh --report
set -uo pipefail

MODE=cleanup
case "${1:-}" in
  --report) MODE=report ;;
  "") ;;
  -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
  *) echo "usage: $(basename "$0") [--report]" >&2; exit 2 ;;
esac

ROOT=${TMP_CLEAN_ROOT:-/tmp}
SNAP_ROOT=${TMP_CLEAN_SNAP_ROOT:-/tmp/snap-private-tmp/snap.chromium/tmp}
AGE_HOURS=${TMP_CLEAN_AGE_HOURS:-2}
DRY_RUN=${TMP_CLEAN_DRY_RUN:-0}
FORCE=${TMP_CLEAN_FORCE:-0}
LOG=${TMP_CLEAN_LOG:-/opt/montanablotter/logs/tmp_cleanup_root.log}
MIN_AGE_MIN=$(( AGE_HOURS * 60 ))

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG" 2>/dev/null || true; }
say() { printf '%s\n' "$*"; log "$*"; }

# ---------------------------------------------------------------- report mode
if [ "$MODE" = report ]; then
  df -h /tmp 2>/dev/null | sed -n '1,2p'
  if [ -d "$SNAP_ROOT" ]; then
    if [ -r "$SNAP_ROOT" ] && [ -x "$SNAP_ROOT" ]; then
      n=$(find "$SNAP_ROOT" -maxdepth 1 -type d \
            \( -name 'org.chromium.Chromium.*' -o -name 'playwright_chromiumdev_profile-*' \) | wc -l)
      b=$(du -sk "$SNAP_ROOT" 2>/dev/null | cut -f1)
      echo "snap profiles: $n dirs, $(( ${b:-0} / 1024 )) MiB under $SNAP_ROOT"
    else
      echo "snap profiles: unreadable as $(id -un) (run as root): $SNAP_ROOT"
    fi
  else
    echo "snap private tmp: not present ($SNAP_ROOT)"
  fi
  exit 0
fi

# ---------------------------------------------------------------- helpers
ancestor_pids() {
  local pid=$$ out=""
  while [ -n "$pid" ] && [ "$pid" != "0" ] && [ "$pid" != "1" ]; do
    out="$out $pid"
    pid=$(awk '/^PPid:/ {print $2; exit}' "/proc/$pid/status" 2>/dev/null)
  done
  printf '%s' "$out"
}

# Real browser processes, matched on the executable image — not the command line,
# so a script or shell whose arguments mention "chromium" cannot trigger a skip.
browser_pids() {
  local p exe
  for p in /proc/[0-9]*; do
    exe=$(readlink "$p/exe" 2>/dev/null) || continue
    case "${exe##*/}" in
      chrome|chromium|headless_shell|chrome_crashpad_handler|msedge)
        printf '%s\n' "${p#/proc/}" ;;
    esac
  done
}

# One snapshot of every path any process holds open (fds) or uses as cwd.
# Run as root this covers all users; unprivileged it covers only the caller.
OPEN_PATHS=$(mktemp) || { echo "tmp_cleanup: cannot create temp file" >&2; exit 1; }
trap 'rm -f "$OPEN_PATHS"' EXIT
: >"$OPEN_PATHS"
for f in /proc/[0-9]*/fd/*; do
  l=$(readlink "$f" 2>/dev/null) || continue
  printf '%s\n' "$l" >>"$OPEN_PATHS"
done
for d in /proc/[0-9]*/cwd; do
  l=$(readlink "$d" 2>/dev/null) || continue
  printf '%s\n' "$l" >>"$OPEN_PATHS"
done

dir_in_use() {
  local dir=$1
  grep -qF -- "$dir/" "$OPEN_PATHS" 2>/dev/null && return 0
  grep -qxF -- "$dir" "$OPEN_PATHS" 2>/dev/null && return 0
  return 1
}

# ---------------------------------------------------------------- guard
if [ "$FORCE" != "1" ]; then
  running=$(browser_pids | tr '\n' ' ')
  if [ -n "$running" ]; then
    say "skipped: browser process(es) running: $running"
    exit 0
  fi
fi
if [ "$(id -u)" -ne 0 ]; then
  say "note: running as $(id -un); /proc access is limited, so profiles of other"
  say "      users may not be protected. Run this from root's crontab."
fi

# ---------------------------------------------------------------- purge
removed=0; freed_kb=0; too_young=0; active=0; in_use=0; failed=0; unreadable=0
declare -A seen=()
roots=("$SNAP_ROOT" "$ROOT")

for root in "${roots[@]}"; do
  [ -d "$root" ] || continue
  if [ ! -r "$root" ] || [ ! -x "$root" ]; then
    say "skip: $root not readable by $(id -un) (run as root to clean root-only /tmp)"
    unreadable=$((unreadable + 1))
    continue
  fi
  while IFS= read -r -d '' d; do
    [ -n "${seen[$d]:-}" ] && continue
    seen[$d]=1

    # live session marker (SingletonLock is a symlink while the browser runs)
    if [ -L "$d/SingletonLock" ] || [ -e "$d/SingletonLock" ]; then
      active=$((active + 1))
      continue
    fi

    # any process with a handle inside the profile
    if dir_in_use "$d"; then
      in_use=$((in_use + 1))
      continue
    fi

    # age by directory mtime (an abandoned profile stops being written to)
    if [ -n "$(find "$d" -maxdepth 0 -mmin -$MIN_AGE_MIN 2>/dev/null)" ]; then
      too_young=$((too_young + 1))
      continue
    fi

    size_kb=$(du -sk "$d" 2>/dev/null | cut -f1)
    size_kb=${size_kb:-0}
    if [ "$DRY_RUN" = "1" ]; then
      say "would delete $d (${size_kb} KiB)"
      removed=$((removed + 1)); freed_kb=$((freed_kb + size_kb))
      continue
    fi
    if rm -rf -- "$d" 2>/dev/null; then
      removed=$((removed + 1)); freed_kb=$((freed_kb + size_kb))
      say "deleted $d (${size_kb} KiB)"
    else
      failed=$((failed + 1))
      say "FAILED to delete $d"
    fi
  done < <(find "$root" -maxdepth 1 -type d \
             \( -name 'org.chromium.Chromium.*' -o -name 'playwright_chromiumdev_profile-*' \) \
             -print0 2>/dev/null)
done

# Keep the log bounded (it logs one line per deleted profile).
if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 1048576 ]; then
  tail -n 2000 "$LOG" >"$LOG.tmp" 2>/dev/null && mv -f "$LOG.tmp" "$LOG" 2>/dev/null || true
fi

summary="tmp_cleanup_root mode=$MODE age=${AGE_HOURS}h roots=$SNAP_ROOT,$ROOT removed=$removed freed_kb=$freed_kb too_young=$too_young active=$active in_use=$in_use failed=$failed unreadable=$unreadable dry_run=$DRY_RUN"
say "$summary"
[ "$failed" -eq 0 ] || exit 1
exit 0