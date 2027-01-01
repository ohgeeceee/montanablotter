#!/usr/bin/env bash
# notify_admin.sh — send one plain-text alert to the monitored admin addresses.
#
# Usage: notify_admin.sh SUBJECT [BODY_FILE|-]
#   With no body argument (or "-"), the body is read from stdin.
#
# Settings come from the environment. cron loads /opt/montanablotter/.env via
# BASH_ENV; when run by hand, source that file first (or export the variables).
#
# If MB_ADMIN_ALERT_EMAILS is empty, no mail is sent — the caller still has its
# log/syslog line, so monitoring never hard-fails on mail configuration.
# MB_NOTIFY_DRY_RUN=1 logs instead of sending (used by tests).
set -uo pipefail

SUBJECT=${1:-"Montana Blotter alert"}
BODY_FILE=${2:--}
LOG=${NOTIFY_LOG:-/opt/montanablotter/logs/ops_alerts.log}
mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
ts() { date -u +%FT%TZ; }

if [ "$BODY_FILE" = "-" ]; then BODY=$(cat); else BODY=$(cat -- "$BODY_FILE" 2>/dev/null || true); fi

if [ "${MB_NOTIFY_DRY_RUN:-0}" = "1" ]; then
  printf '%s DRY-RUN subject=%s recipients=%s\n' \
    "$(ts)" "$SUBJECT" "${MB_ADMIN_ALERT_EMAILS:-<unset>}" >>"$LOG" 2>/dev/null || true
  printf '%s\n' "$BODY"
  exit 0
fi

RECIPIENTS=${MB_ADMIN_ALERT_EMAILS:-}
if [ -z "$RECIPIENTS" ]; then
  printf '%s NOTIFY skipped: MB_ADMIN_ALERT_EMAILS is empty\n' "$(ts)" >>"$LOG" 2>/dev/null || true
  exit 0
fi

TMPBODY=$(mktemp) || exit 1
printf '%s\n' "$BODY" >"$TMPBODY"
trap 'rm -f "$TMPBODY"' EXIT

/opt/montanablotter/venv/bin/python3 - "$SUBJECT" "$TMPBODY" <<'PY'
import os
import smtplib
import sys
from email.message import EmailMessage

subject, path = sys.argv[1], sys.argv[2]
body = open(path, encoding="utf-8", errors="replace").read()
raw = [a for a in os.environ.get("MB_ADMIN_ALERT_EMAILS", "").replace(",", " ").split() if a]
if not raw:
    sys.exit(0)

server = os.environ.get("MB_SMTP_SERVER") or ""
port = int(os.environ.get("MB_SMTP_PORT") or 587)
user = os.environ.get("MB_SMTP_USER") or os.environ.get("MB_EMAIL_USER") or ""
password = os.environ.get("MB_SMTP_PASSWORD") or ""
if not (server and user and password):
    sys.exit(3)

msg = EmailMessage()
msg["Subject"] = subject
msg["From"] = user
msg["To"] = ", ".join(raw)
msg.set_content(body)

with smtplib.SMTP(server, port, timeout=10) as client:
    client.starttls()
    client.login(user, password)
    client.send_message(msg)
PY
rc=$?
if [ "$rc" -eq 0 ]; then
  printf '%s SENT subject=%s to=%s\n' "$(ts)" "$SUBJECT" "$RECIPIENTS" >>"$LOG" 2>/dev/null || true
else
  printf '%s SEND FAILED rc=%s subject=%s\n' "$(ts)" "$rc" "$SUBJECT" >>"$LOG" 2>/dev/null || true
fi
exit "$rc"