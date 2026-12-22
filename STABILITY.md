# Stability/memory fixes — agent/stability (2026-12-22)

Status: implemented and committed on `agent/stability`. Host work that needed no
root is live. Swap and systemd memory ceilings are staged with exact commands
because passwordless sudo does not cover `swapon`, `/etc/fstab`, systemd
drop-ins or `set-property`.

## Done on the host

- Killed 6 orphaned Hermes processes, all started Dec 12/13 (before Dec 20),
  children of old bare-bash session leaders, in old session scopes, with no
  listening TCP sockets, and not the current gateway:
  - 2490621 (Dec 12 02:42, 258 MB)
  - 2507707 (Dec 12 05:21, 302 MB)
  - 2521884 (Dec 12 05:43, 285 MB)
  - 2879063 (Dec 13 02:45, 296 MB)
  - 2894672 (Dec 13 02:54, 276 MB)
  - 2898357 (Dec 13 02:56, 280 MB)
  They exited on SIGTERM; no SIGKILL was needed. Freed ~1.6 GiB RSS.
  Left alone: current gateway PID 42869 (started Dec 22 03:23) and its child
  51187 (started 03:48). PID 32641 did not exist.
- `/tmp` cleanup: removed 5,486 stale regular files older than 2 h (all
  ubuntu-owned; none were sockets/FIFOs/directories). `/tmp` is a 3.9 GiB
  tmpfs with `usrquota`; ubuntu was at the 3.2 GiB quota, which caused SQLite
  "disk I/O errors" on test DBs. `/tmp` is now ~3.0/3.9 GiB used (~990 MiB
  free), but other agents' temp files can refill it; the hourly cron keeps it
  in check (age >2 h, open files skipped).
- Installed `tmp_cleanup.sh` and `monitor_memory.sh` at
  `/opt/montanablotter/scripts/ops/` (mode 0755) and added two entries to
  ubuntu's crontab:
  - `*/5 * * * *` monitor (logs to `/opt/montanablotter/logs/memory_monitor.log`,
    stderr to `memory_monitor.err.log`)
  - `17 * * * *` tmp cleanup (logs to `/opt/montanablotter/logs/tmp_cleanup.log`)
  The original 288-line crontab was preserved; the live crontab is 298 lines
  with 42 `job_runner.py` entries plus the 2 new lines. (An early cron install
  briefly replaced the crontab with only the new snippet; it was restored from
  the backup and re-verified before any further changes.)

## Staged, needs root (not applied)

- 2 GiB swap: `ops/systemd/enable-swap.sh` (idempotent, falls back from
  `fallocate` to `dd` if the kernel rejects the fallocate layout, adds
  `/etc/fstab`).
- systemd drop-ins: `ops/systemd/mtblotter-50-memory.conf`
  (`MemoryHigh=1500M`, `MemoryMax=2200M`) and
  `ops/systemd/snitchdirectory-50-memory.conf`
  (`MemoryHigh=512M`, `MemoryMax=1024M`).
  `systemctl show` currently reports `MemoryHigh=infinity` /
  `MemoryMax=infinity` for both units; no drop-in directory exists yet.
- `gunicorn.conf.py`: `max_requests` 10000 → 1500, jitter 1000 → 250 (repo).
  Production `/opt/montanablotter/gunicorn.conf.py` and the running workers
  still use 10000/1000 until the file is deployed and reloaded/restarted.

## Files changed

- `gunicorn.conf.py` (max_requests/jitter)
- `scripts/ops/tmp_cleanup.sh` (new; installed)
- `scripts/ops/monitor_memory.sh` (new; installed)
- `ops/systemd/mtblotter-50-memory.conf` (new)
- `ops/systemd/snitchdirectory-50-memory.conf` (new)
- `ops/systemd/enable-swap.sh` (new)
- `ops/cron/agent-stability` (new cron fragment)
- `tests/test_tmp_cleanup.py` (new: 3 tests)
- `tests/test_monitor_memory.py` (new: 2 tests)
- `STABILITY.md` (this file)

## Verification

- `free -h` after the kill: 5.9 Gi used / 1.0 Gi free / 1.8 Gi available
  (before: 7.3 Gi used / 132 Mi free / 420 Mi available). Current readings are
  lower again because other parallel agents are running (7.2 Gi used, ~521 Mi
  available at last check).
- `swapon --show`: empty — swap was not added (no root).
- `systemctl show mtblotter -p MemoryCurrent,MemoryPeak,MemoryHigh,MemoryMax`:
  1,011,732,480 / 1,159,434,240 / infinity / infinity bytes.
  `snitchdirectory`: 73,912,320 / 134,270,976 / infinity / infinity.
- `pytest tests/test_tmp_cleanup.py tests/test_monitor_memory.py -q`: 5 passed.
- Monitor with a synthetic nginx log: 20 recent 504s + 20 two-hour-old 504s +
  5×200 → exit 2, `nginx504=20` (old and 200 excluded). 20 old 504s + 50×200
  → exit 0, `nginx504=0`. Real `/var/log/nginx/access.log`: 1×504/2×502 in the
  last 60 min; 22×504/6×502 in the last 240 min (the 01:17–01:58 incident).
- Cleanup dry run with the fixed script: 0 files older than 2h (nothing left
  to delete); the pre-fix dry run listed 5,486 would-delete / 0 kept-open.
- Key pages over HTTPS (all 200):
  - `/jail-bookings` 3.606 s, 422,549 B
  - `/record/18345` 0.373 s, 62,687 B
  - `/cities` 0.488 s, 118,757 B
  - `/?county=Yellowstone` 0.664 s, 62,340 B
  - `/blotter` 0.151 s, 108,782 B
  - `/api/jail-bookings` 1.122 s, 365,973 B

## Known bug fixed during implementation

The first cleanup run used `fuser -s -- "$f"`. `fuser` does not support `--`,
so that check always failed and the script could delete open files. Fixed to
`fuser -s "$f"` (absolute paths cannot start with `-`), reinstalled to
`/opt`, and covered by the open-file test. The post-fix dry run finds no files
older than 2h. Deleted-but-open files seen via `lsof +L1` are gunicorn worker
temp files and a pytest process that started at 04:03 (after the cleanup), so
the 03:56–04:00 cleanup did not target them. If anything looks off in app
logs after 04:00, that is the thing to check.

## Commands you must run (root — `sudo -n` does not permit these)

1) 2 GiB swap:

```bash
sudo /home/ubuntu/tmp/agents/stability/ops/systemd/enable-swap.sh
# equivalent manual steps:
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h; swapon --show
```

2) Memory ceilings (drop-ins + immediate apply; no restart required for
`set-property`, but a restart may be needed later for other changes):

```bash
sudo mkdir -p /etc/systemd/system/mtblotter.service.d /etc/systemd/system/snitchdirectory.service.d
sudo cp ops/systemd/mtblotter-50-memory.conf /etc/systemd/system/mtblotter.service.d/50-memory.conf
sudo cp ops/systemd/snitchdirectory-50-memory.conf /etc/systemd/system/snitchdirectory.service.d/50-memory.conf
sudo systemctl daemon-reload
sudo systemctl set-property mtblotter.service MemoryHigh=1500M MemoryMax=2200M
sudo systemctl set-property snitchdirectory.service MemoryHigh=512M MemoryMax=1024M
systemctl show mtblotter snitchdirectory -p MemoryCurrent,MemoryPeak,MemoryHigh,MemoryMax
```

3) Gunicorn `max_requests` after merge/deploy:

```bash
# ensure /opt/montanablotter/gunicorn.conf.py has 1500 / 250
sudo systemctl reload mtblotter
# only if the new value is not picked up (maintenance window):
# sudo systemctl restart mtblotter
curl -sS -o /dev/null -w '%{http_code}\n' https://mtblotter.com/blotter
```

4) If a deploy reinstalls the crontab, re-append `ops/cron/agent-stability`
(or the two command lines) to the user/root crontab. The current live crontab
already has them.

## Risks / blockers

- **No passwordless sudo for swap/fstab/drop-ins/set-property.** `sudo -n -l`
  allows only mtblotter/snitch start/stop/restart/status/reload, `nginx -t`/
  reload and ufw. Swap and the memory ceilings are staged, not active. This is
  the main blocker; the host remains swap-less with other agents competing for
  RAM.
- Memory is still tight due to parallel agents (7.2/7.8 Gi used, ~521 Mi
  available at last check). The six orphans were ~1.6 GiB of that; swap is the
  real safety net.
- `/tmp` is a 3.9 GiB `usrquota` tmpfs; ubuntu was at the 3.2 GiB quota. The
  cleanup removed 5,486 files, but other agents can refill it. The hourly cron
  deletes only >2 h regular files that are not open.
- The gunicorn change is not deployed/restarted; production still uses
  10000/1000 until step 3.
- Monitoring writes to log/syslog and optionally posts to
  `MB_MONITOR_WEBHOOK_URL` if set; no push channel is configured, so the
  orchestrator must tail `/opt/montanablotter/logs/memory_monitor.log` or set a
  webhook in the cron environment. The cron entry redirects stderr to
  `memory_monitor.err.log`.
- The monitor's 504/502 check covers the last 60 minutes and last 20k log
  lines, so historical incidents will not re-alert (by design).
- The first cleanup run had the inert `fuser --` check; it is fixed and
  reinstalled. The fixed script now skips open files.