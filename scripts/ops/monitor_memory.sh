#!/usr/bin/env bash
# monitor_memory.sh — lightweight OOM / memory / HTTP 504-502 watchdog.
#
# Checks every run (cron every 5 minutes):
#   * available RAM vs WARN/CRIT thresholds (defaults 1024/512 MiB)
#   * swap usage vs WARN threshold (default 256 MiB)
#   * cgroup oom_kill deltas for mtblotter/snitchdirectory (or system-wide)
#   * nginx 502/504 count in the tail of the access log (default last 20k)
#   * hermes processes older than 72h with high RSS (informational)
#
# Alerts go to the log, syslog (logger), and optionally MB_MONITOR_WEBHOOK_URL
# (curl POST JSON). CRITICAL alerts also email MB_ADMIN_ALERT_EMAILS through
# notify_admin.sh (the /tmp check already did this; OOM/504/worker-kill now do too).
# Alerts are cooldown-limited per key to avoid spam.
# Exit codes: 0 ok, 1 warning, 2 critical. Always exits 0 if the lock is held.
set -uo pipefail

LOG=${MONITOR_LOG:-/opt/montanablotter/logs/memory_monitor.log}
STATE=${MONITOR_STATE:-/opt/montanablotter/logs/memory_monitor.state}
LOCK=${MONITOR_LOCK:-/tmp/mtblotter-memory-monitor.lock}
WEBHOOK=${MB_MONITOR_WEBHOOK_URL:-}
ACCESS_LOG=${NGINX_ACCESS_LOG:-/var/log/nginx/access.log}
WARN_AVAILABLE_MB=${WARN_AVAILABLE_MB:-1024}
CRIT_AVAILABLE_MB=${CRIT_AVAILABLE_MB:-512}
WARN_SWAP_MB=${WARN_SWAP_MB:-256}
STATUS504_THRESHOLD=${STATUS504_THRESHOLD:-10}
STATUS502_THRESHOLD=${STATUS502_THRESHOLD:-5}
ALERT_COOLDOWN_S=${ALERT_COOLDOWN_S:-1800}
LOG_LINES=${MONITOR_LOG_LINES:-20000}
STALE_HERMES_HOURS=${STALE_HERMES_HOURS:-72}

mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
mkdir -p "$(dirname "$STATE")" 2>/dev/null || true

exec 9>"$LOCK" 2>/dev/null || true
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || exit 0
fi

now=$(date -u +%FT%TZ)
now_epoch=$(date +%s)

mem_kb() { awk -v k="$1" '$1 == k ":" {print $2; found=1} END {if (!found) print 0}' /proc/meminfo; }
mem_total=$(mem_kb MemTotal)
mem_avail=$(mem_kb MemAvailable)
swap_total=$(mem_kb SwapTotal)
swap_free=$(mem_kb SwapFree)
mb() { echo $(( ${1:-0} / 1024 )); }

avail_mb=$(mb "$mem_avail")
swap_used_mb=$(mb $(( swap_total - swap_free )))
tmp_used=$(df -Pk /tmp 2>/dev/null | awk 'NR==2 {print $3}')
tmp_total=$(df -Pk /tmp 2>/dev/null | awk 'NR==2 {print $2}')
TMP_WARN_PCT=${TMP_WARN_PCT:-80}
TMP_CRIT_PCT=${TMP_CRIT_PCT:-90}
tmp_pct=$(df -Pk /tmp 2>/dev/null | awk 'NR==2 {gsub("%", "", $5); print $5+0}')
[ -n "${tmp_pct:-}" ] || tmp_pct=0
tmp_used_mb=$(( ${tmp_used:-0} / 1024 ))
tmp_total_mb=$(( ${tmp_total:-0} / 1024 ))

level=0
reasons=()
alert() {
  local key=$1 lvl=$2 msg=$3 email=${4:-0} last body notify_bin
  last=$(tac "$STATE" 2>/dev/null | awk -v k="$key" '$1 == k {print $2; exit}')
  if [ -n "${last:-}" ] && [ $((now_epoch - last)) -lt "$ALERT_COOLDOWN_S" ]; then
    return 0
  fi
  printf '%s %s %s\n' "$now" "$lvl" "$msg" >>"$LOG" 2>/dev/null || true
  if command -v logger >/dev/null 2>&1; then
    logger -t mtblotter-stability -p "user.$( [ "$lvl" = CRITICAL ] && echo err || echo warning )" "$msg" 2>/dev/null || true
  fi
  if [ -n "$WEBHOOK" ] && command -v curl >/dev/null 2>&1; then
    curl -fsS -m 5 -H 'Content-Type: application/json' \
      -d "$(printf '{"text":"%s: %s"}' "$lvl" "$msg")" "$WEBHOOK" >/dev/null 2>&1 || true
  fi
  notify_bin=${NOTIFY_BIN:-/opt/montanablotter/scripts/ops/notify_admin.sh}
  if [ "$email" = "1" ] && [ -x "$notify_bin" ]; then
    body=$(printf '%s\n\nHost: %s\nTime: %s\nCheck: monitor_memory.sh (every 5 min)' \
      "$msg" "$(hostname)" "$now")
    printf '%s\n' "$body" | NOTIFY_LOG="${NOTIFY_LOG:-/opt/montanablotter/logs/ops_alerts.log}" \
      "$notify_bin" "[$lvl] $msg" - >/dev/null 2>&1 || true
  fi
  printf '%s %s\n' "$key" "$now_epoch" >>"$STATE" 2>/dev/null || true
  # keep state bounded
  if [ -f "$STATE" ] && [ "$(wc -l <"$STATE")" -gt 500 ]; then
    tail -n 200 "$STATE" >"$STATE.tmp" 2>/dev/null && mv -f "$STATE.tmp" "$STATE" 2>/dev/null || true
  fi
}

# --- memory ---
if [ "$avail_mb" -le "$CRIT_AVAILABLE_MB" ]; then
  level=2; reasons+=("CRITICAL available=${avail_mb}MiB <= ${CRIT_AVAILABLE_MB}MiB")
  alert oom_available CRITICAL "available RAM ${avail_mb}MiB <= ${CRIT_AVAILABLE_MB}MiB" 1
elif [ "$avail_mb" -le "$WARN_AVAILABLE_MB" ]; then
  level=1; reasons+=("WARN available=${avail_mb}MiB <= ${WARN_AVAILABLE_MB}MiB")
  alert oom_available WARNING "available RAM ${avail_mb}MiB <= ${WARN_AVAILABLE_MB}MiB"
fi

if [ "$swap_used_mb" -ge "$WARN_SWAP_MB" ]; then
  [ "$level" -lt 1 ] && level=1
  reasons+=("WARN swap_used=${swap_used_mb}MiB >= ${WARN_SWAP_MB}MiB")
  alert swap_used WARNING "swap used ${swap_used_mb}MiB >= ${WARN_SWAP_MB}MiB"
fi

# --- OOM kills (per-service cgroup, fallback system-wide) ---
oom_read() { [ -r "$1" ] && awk '/^oom_kill/ {print $2; found=1} END {if (!found) print 0}' "$1"; }
oom_system=$(oom_read /sys/fs/cgroup/system.slice/mtblotter.service/memory.events)
oom_snitch=$(oom_read /sys/fs/cgroup/system.slice/snitchdirectory.service/memory.events)
if [ -z "${oom_system:-}" ] && [ -z "${oom_snitch:-}" ]; then
  oom_system=$(oom_read /sys/fs/cgroup/memory.events)
fi
oom_now=$(( ${oom_system:-0} + ${oom_snitch:-0} ))
oom_last=$(awk '$1 == "oom_kill_total" {print $2}' "$STATE" 2>/dev/null | tail -1)
if [ -z "${oom_last:-}" ]; then
  printf 'oom_kill_total %s\n' "$oom_now" >>"$STATE" 2>/dev/null || true
elif [ "$oom_now" -gt "$oom_last" ]; then
  level=2
  reasons+=("CRITICAL oom_kill delta=$((oom_now - oom_last)) (total ${oom_now})")
  alert oom_kill CRITICAL "OOM kill detected: delta=$((oom_now - oom_last)), total=${oom_now}" 1
fi

# --- nginx 502/504 (last MONITOR_STATUS_WINDOW_MIN, capped at LOG_LINES) ---
STATUS_WINDOW_MIN=${MONITOR_STATUS_WINDOW_MIN:-60}
if [ -r "$ACCESS_LOG" ]; then
  cutoff=$(date -u -d "-${STATUS_WINDOW_MIN} minutes" +%s)
  read -r c504 c502 total < <(tail -n "$LOG_LINES" "$ACCESS_LOG" 2>/dev/null | TZ=UTC awk -v cutoff="$cutoff" '
    BEGIN {
      split("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec", mn, " ")
      for (i = 1; i <= 12; i++) mnum[mn[i]] = i
    }
    {
      n = split($0, p, "\"")
      if (n < 3) next
      status = ""
      for (i = 1; i < n; i++) {
        if (match(p[i + 1], /^[ \t]*[0-9]{3}([ \t]|$)/)) {
          status = p[i + 1]
          sub(/^[ \t]+/, "", status)
          status = substr(status, 1, 3)
          break
        }
      }
      if (status != "504" && status != "502") next
      ts = $4
      gsub(/^\[/, "", ts)
      split(ts, a, /[\/ :]/)
      if (a[2] !~ /^[A-Z][a-z]{2}$/ || a[1] !~ /^[0-9]+$/ || a[3] !~ /^[0-9]{4}$/) next
      epoch = mktime(a[3] " " mnum[a[2]] " " a[1] " " a[4] " " a[5] " " a[6])
      if (epoch < cutoff) next
      total++
      c[status]++
    }
    END { printf "%d %d %d\n", c["504"] + 0, c["502"] + 0, total + 0 }')
  if [ "${c504:-0}" -ge "$STATUS504_THRESHOLD" ]; then
    level=2; reasons+=("CRITICAL nginx 504=${c504} in last ${STATUS_WINDOW_MIN}m")
    alert nginx_504 CRITICAL "nginx 504 count ${c504} in last ${STATUS_WINDOW_MIN} minutes" 1
  elif [ "${c502:-0}" -ge "$STATUS502_THRESHOLD" ]; then
    [ "$level" -lt 1 ] && level=1
    reasons+=("WARN nginx 502=${c502} in last ${STATUS_WINDOW_MIN}m")
    alert nginx_502 WARNING "nginx 502 count ${c502} in last ${STATUS_WINDOW_MIN} minutes"
  fi
else
  reasons+=("INFO nginx access log not readable: $ACCESS_LOG")
fi

# --- gunicorn worker timeouts / post-timeout SIGKILLs -----------------------
# Gunicorn logs "Worker (pid:..) was sent SIGKILL! Perhaps out of memory?"
# when it kills a worker that missed its heartbeat/timeout. That string is not
# evidence of a cgroup OOM (see memory.events); count the real signal instead.
gj_kills=0
if command -v journalctl >/dev/null 2>&1; then
  gj_kills=$(journalctl -u mtblotter --since "-1 hour" --no-pager 2>/dev/null \
    | grep -cE "WORKER TIMEOUT|was sent SIGKILL! Perhaps out of memory\?")
  gj_kills=${gj_kills:-0}
fi
if [ "${gj_kills:-0}" -gt 0 ]; then
  level=2; reasons+=("CRITICAL gunicorn worker timeout/kill=${gj_kills} in last 60m")
  alert gunicorn_worker_kill CRITICAL "gunicorn worker timeout/SIGKILL count=${gj_kills} in last 60m (journalctl -u mtblotter)" 1
fi

# --- /tmp usage (tmpfs; root-only snap Chromium profiles can fill it) ---
if [ "$tmp_pct" -ge "$TMP_CRIT_PCT" ]; then
  level=2; reasons+=("CRITICAL /tmp ${tmp_pct}% >= ${TMP_CRIT_PCT}%")
  alert tmp_usage CRITICAL "/tmp is ${tmp_pct}% full (${tmp_used_mb}MiB/${tmp_total_mb}MiB). Run /opt/montanablotter/scripts/ops/tmp_cleanup_root.sh (root cron) to reclaim abandoned Chromium profiles." 1
elif [ "$tmp_pct" -ge "$TMP_WARN_PCT" ]; then
  [ "$level" -lt 1 ] && level=1
  reasons+=("WARN /tmp ${tmp_pct}% >= ${TMP_WARN_PCT}%")
  alert tmp_usage WARNING "/tmp is ${tmp_pct}% full (${tmp_used_mb}MiB/${tmp_total_mb}MiB); consider tmp_cleanup_root.sh." 1
fi

# --- stale hermes processes (informational) ---
stale_hermes=$(ps -eo etimes,rss,comm --no-headers 2>/dev/null |
  awk -v h="$STALE_HERMES_HOURS" '$3 == "hermes" && $1 > h * 3600 && $2 > 150000 {n++; s += $2} END {printf "%d %d\n", n + 0, s + 0}')
read -r stale_n stale_kb <<<"${stale_hermes:-0 0}"
if [ "${stale_n:-0}" -gt 0 ]; then
  reasons+=("INFO stale_hermes=${stale_n} rss=$((${stale_kb:-0} / 1024))MiB (>${STALE_HERMES_HOURS}h, >150MiB)")
fi

summary="$now level=$level avail=${avail_mb}MiB swap_used=${swap_used_mb}MiB tmp_used=${tmp_used_mb:-?}/${tmp_total_mb:-?}MiB tmp_pct=${tmp_pct}% oom_kill=${oom_now} gunicorn_kills=${gj_kills:-0} nginx504=${c504:-0} nginx502=${c502:-0} stale_hermes=${stale_n:-0}"
printf '%s %s\n' "$now" "$summary" >>"$LOG" 2>/dev/null || true
if [ "${#reasons[@]}" -gt 0 ]; then
  printf '%s %s\n' "$now" "${reasons[*]}" >>"$LOG" 2>/dev/null || true
fi
echo "$summary"
exit "$level"