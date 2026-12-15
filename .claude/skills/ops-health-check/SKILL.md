---
name: ops-health-check
description: Use when checking mtblotter.com operational health — site, services, cron jobs, source freshness, disk, TLS, and backups — and deciding what is safe to fix.
---

# Ops health check

Run a read-only health pass, separate symptoms from causes, and fix only within the approved tiers in `MISSION.md`. Do not restart the web service, deploy, pull, or write production data without explicit approval.

## Use when
- A user, alert, or routine check says the site or a feed is down, slow, stale, or wrong.
- Before or after a change, or on a scheduled check.

## Checks in order
1. **Public site.** `curl -fsS -o /dev/null -w '%{http_code}\n' https://mtblotter.com/healthz` and `/`; check for 5xx, timeouts, or unexpected redirects. A 200 means reachable, not fresh.
2. **Services.** `systemctl is-active mtblotter nginx`; inspect `systemctl show mtblotter.service --property=ActiveState,SubState,ExecMainPID,ExecMainStatus`; tail `journalctl -u mtblotter -n 100 --no-pager` for startup or traceback errors.
3. **Jobs.** Run `./script_watchdog.py` (or the venv path) for the monitored-job table. For a stale job, query `scheduled_job_state` for `last_status`, `last_exit_code`, and `last_finished_at`. Many jail jobs share `logs/jail_booking_ingest.log`, so one mtime can hide a stalled county; `job_runner` records completion, and a fresh failure log is not proof of success.
4. **Sources.** Run `python -m services.ops.source_health --json` (the scheduled collector, :06) or read the latest `source_health_snapshots`; check `/admin/operations/source-health` and open `source_health_alerts` (the evaluator runs at :37). Treat "disabled by agency", "maintenance mode", 404, and 403 as source/agency issues, not your parser.
5. **Host.** `df -h / /root /tmp` — `/tmp` is a tmpfs and fills with Chromium snapshots. Alert at 80% usage and again at 90%. Check TLS with `echo | openssl s_client -connect mtblotter.com:443 -servername mtblotter.com 2>/dev/null | openssl x509 -noout -dates` or `certbot certificates`; alert at 21 days remaining.
6. **Backup and mail.** Newest `blotter.db` backup age and `logs/backup.log`; `logs/mail.log` freshness for email intake. Do not delete backups or PDFs.

## Triage
- **Site down, services active:** nginx/proxy, upstream port, recent config/deploy; compare `/healthz` with `/`.
- **Service active, 5xx:** traceback in journal; recent code/schema change; roll back only with approval.
- **Job stale:** read exit status and the source first. If a worker has been silent >30 minutes and the work is idempotent, a worker restart is Yellow per `MISSION.md`; a web restart or deploy is Red.
- **One county stale:** source/portal/format issue; use `ingestion-debug`. Do not bulk-delete rows to make the count look right.
- **Disk/TLS/backup:** remediate per Yellow (snapshot DB, rotate a >100MB log, renew through the existing cert channel) and report. No manual DB writes.

## Output format
- Status table: check, expected, observed, severity (ok/warn/critical).
- Most likely cause and confidence, with evidence (commands/output).
- Action taken or needed, with tier (Green/Yellow/Red) and whether approval is required.
- Verification after any action, plus rollback.
- What you deliberately did not do.

## Example of a good result
"`/healthz` 200; mtblotter and nginx active; watchdog shows `jail_booking_ingest_hill` stale at 7h. `scheduled_job_state` shows last_status=error, exit 1; the source probe returns 200 but the PDF date is 6 days old. Root cause: a stale source was accepted by the job. Fix: refresh the age guard and retry after backup; no web restart or deploy. Scoped test passes."

## Common mistakes
- Treating HTTP 200 or an active systemd unit as "data is fresh".
- Trusting a shared log mtime for one county's job.
- Restarting the web service or deploying to fix a single job.
- Restarting before reading the exit status or traceback.
- Deleting logs, backups, or PDFs to clear an alert.
- Running heavy scrapers or probes during peak hours.
- Ignoring pre-existing failures and blaming the current change.