#!/usr/bin/env python3
"""fleet-panel node collector.

Outbound-only: it registers with the hub, sends heartbeats/metrics/services/
logs/agent summaries, and executes allowlisted tasks queued by the hub.  It
does not listen on a port and does not run arbitrary shell commands.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE = Path(__file__).resolve().parent
PIPELINE = BASE / "pipeline"
COLLECTOR_VERSION = "1.0.0"
HUB_URL_DEFAULT = os.environ.get("FLEET_HUB_URL", "http://127.0.0.1:8765")
NODE_ID = os.environ.get("FLEET_NODE_ID", "")
TOKEN = os.environ.get("FLEET_TOKEN", "")
SCOPE = os.environ.get("FLEET_SCOPE", "system")
HELPER = os.environ.get("FLEET_PRIVILEGED_HELPER", "/usr/local/lib/fleet-panel/ctl.py")
BLOTTER_DB = os.environ.get("FLEET_BLOTTER_DB", "/opt/montanablotter/blotter.db")
HERMES_JOBS = os.environ.get("FLEET_HERMES_JOBS", "/home/ubuntu/.hermes/cron/jobs.json")
POLL_SECONDS = max(5, int(os.environ.get("FLEET_POLL_SECONDS", "15")))
LOG_LINES = max(20, min(int(os.environ.get("FLEET_LOG_LINES", "100")), 400))
LOG_MAX_BYTES = max(20_000, min(int(os.environ.get("FLEET_LOG_MAX_BYTES", "200000")), 2_000_000))


def split_list(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[;,|]", value or "") if item.strip()]


def env_list(name: str, default: str = "") -> list[str]:
    return split_list(os.environ.get(name, default))


FILE_ROOTS = [Path(p).resolve() for p in env_list("FLEET_FILE_ROOTS", "/opt/montanablotter/logs;/opt/montanablotter/services;/opt/montanablotter/agent-queue")]
LOG_FILES = env_list("FLEET_LOG_FILES", "/opt/montanablotter/logs/*.log")
ALLOWED_UNITS = set(env_list("FLEET_ALLOWED_UNITS", "mtblotter.service;snitchdirectory.service;snitchdirectory-bot.service;tailscaled.service;nginx.service;redis-server.service"))
DENY_GLOBS = [
    "*.env", ".env", "*.env.*", "*.key", "*.pem", "*.p12", "*.pfx",
    ".admin_password", ".viewer_password", ".secret_key",
    "fleet.db", "fleet.db-wal", "fleet.db-shm",
    "*.db", "*.sqlite", "*.sqlite3", "*.token", "prod.token",
    "id_rsa*", "id_ed25519*", "*.log.*.gz", "*.wal", "*.shm",
]
DENY_PATHS = {Path("/root"), Path("/home/ubuntu/.ssh"), Path("/etc/ssh")}


class CollectorError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http(method: str, path: str, payload: dict[str, Any] | None = None, token: str | None = None) -> dict[str, Any]:
    url = HUB_URL_DEFAULT.rstrip("/") + path
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": f"fleet-collector/{COLLECTOR_VERSION}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            body = response.read().decode("utf-8", "replace")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:1000]
        raise CollectorError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise CollectorError(f"hub unreachable: {exc.reason}") from exc


def run(args: list[str], timeout: int = 20, env: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": proc.stdout[-20000:], "stderr": proc.stderr[-20000:]}
    except subprocess.TimeoutExpired as exc:
        return {"ok": False, "returncode": 124, "stdout": (exc.stdout or "")[-20000:] if isinstance(exc.stdout, str) else "", "stderr": "timeout"}
    except Exception as exc:
        return {"ok": False, "returncode": -1, "stdout": "", "stderr": str(exc)}


def systemctl(*args: str) -> dict[str, Any]:
    cmd = ["systemctl"]
    if SCOPE == "user":
        cmd.append("--user")
    return run([*cmd, *args], timeout=20)


def config() -> dict[str, Any]:
    return {
        "scope": SCOPE,
        "file_roots": [str(p) for p in FILE_ROOTS],
        "log_files": LOG_FILES,
        "allowed_units": sorted(ALLOWED_UNITS),
        "blotter_db": BLOTTER_DB,
        "hermes_jobs": HERMES_JOBS,
        "privileged_helper": HELPER,
        "poll_seconds": POLL_SECONDS,
    }


def is_within(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(resolved == root or root in resolved.parents for root in roots)


def denied_path(path: Path) -> bool:
    name = path.name.lower()
    if any(path == denied or denied in path.parents for denied in DENY_PATHS):
        return True
    return any(path.match(glob) or name == glob.lstrip("*.") for glob in DENY_GLOBS)


def allowed_file(raw: str, roots: list[Path] | None = None) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise CollectorError("path must be absolute")
    roots = roots or FILE_ROOTS
    if not is_within(path, roots):
        raise CollectorError(f"path is outside allowed roots: {path}")
    if denied_path(path):
        raise CollectorError(f"path is denied by policy: {path}")
    return path


# ---------------------------------------------------------------------------
# metrics / inventory


def _read_cpu_times() -> tuple[float, float] | None:
    try:
        first = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
        parts = [int(x) for x in first.split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        return total, idle
    except Exception:
        return None


_prev_cpu: tuple[float, float] | None = None


def cpu_percent() -> float | None:
    global _prev_cpu
    current = _read_cpu_times()
    if current is None:
        return None
    if _prev_cpu is None:
        _prev_cpu = current
        return None
    total_delta = current[0] - _prev_cpu[0]
    idle_delta = current[1] - _prev_cpu[1]
    _prev_cpu = current
    if total_delta <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (total_delta - idle_delta) / total_delta))


def memory_percent() -> float | None:
    try:
        values: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                values[key] = int(value.strip().split()[0])
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", values.get("MemFree", 0))
        if total <= 0:
            return None
        return round(100.0 * (total - available) / total, 1)
    except Exception:
        return None


def disk_info() -> tuple[float | None, list[dict[str, Any]]]:
    disks = []
    for mount in ["/", "/opt", "/tmp"]:
        try:
            usage = shutil.disk_usage(mount)
            percent = round(100.0 * (usage.used - usage.avail) / usage.total, 1) if usage.total else None
            disks.append({"mount": mount, "total": usage.total, "used": usage.used, "free": usage.free, "percent": percent})
        except OSError:
            continue
    percent = max((d["percent"] or 0 for d in disks), default=None)
    return percent, disks


def uptime_seconds() -> int | None:
    try:
        return int(float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0]))
    except Exception:
        return None


def load_average() -> list[float] | None:
    try:
        return [float(x) for x in Path("/proc/loadavg").read_text(encoding="utf-8").split()[:3]]
    except Exception:
        return None


def _powershell_json(command: str) -> Any:
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if proc.returncode != 0:
            return None
        return json.loads(proc.stdout.strip())
    except Exception:
        return None


def windows_metrics() -> dict[str, Any]:
    data: dict[str, Any] = {"cpu_percent": None, "memory_percent": None, "disk_percent": None, "uptime_s": None}
    obj = _powershell_json(
        "$m=Get-CimInstance Win32_OperatingSystem; $c=Get-CimInstance Win32_Processor; "
        "[pscustomobject]@{ uptime=[int]((Get-Date)-$m.LastBootUpTime).TotalSeconds; cpu=($c | Measure-Object -Property LoadPercentage -Average).Average; "
        "mem_total=$m.TotalVisibleMemorySize; mem_free=$m.FreePhysicalMemory }"
    )
    if isinstance(obj, dict):
        data["uptime_s"] = obj.get("uptime")
        if obj.get("cpu") is not None:
            data["cpu_percent"] = round(float(obj["cpu"]), 1)
        if obj.get("mem_total") and obj.get("mem_free") is not None:
            data["memory_percent"] = round(100.0 * (float(obj["mem_total"]) - float(obj["mem_free"])) / float(obj["mem_total"]), 1)
    disks = []
    for drive in ["C:", "D:"]:
        try:
            usage = shutil.disk_usage(drive)
            disks.append({"mount": drive, "total": usage.total, "used": usage.used, "free": usage.free, "percent": round(100.0 * (usage.used - usage.free) / usage.total, 1)})
        except OSError:
            pass
    if disks:
        data["disk_percent"] = max(d["percent"] for d in disks)
        data["disks"] = disks
    return data


def collect_metrics() -> dict[str, Any]:
    if platform.system() == "Windows":
        data = windows_metrics()
        data.update({
            "hostname": socket.gethostname(),
            "platform": "windows",
            "ts": now_iso(),
            "load1": None,
            "disks": data.get("disks", []),
        })
        return data
    cpu = cpu_percent()
    mem = memory_percent()
    disk, disks = disk_info()
    uptime = uptime_seconds()
    load = load_average()
    return {
        "cpu_percent": cpu,
        "memory_percent": mem,
        "disk_percent": disk,
        "uptime_s": uptime,
        "load1": load[0] if load else None,
        "load5": load[1] if load else None,
        "load15": load[2] if load else None,
        "disks": disks,
        "hostname": socket.gethostname(),
        "platform": "linux",
        "ts": now_iso(),
    }


def _parse_systemd_units() -> list[dict[str, Any]]:
    result = run(["systemctl", "list-units", "--type=service", "--all", "--no-pager", "--no-legend"], timeout=20)
    units = []
    if result["ok"]:
        for line in result["stdout"].splitlines():
            parts = line.split()
            if len(parts) >= 3:
                units.append({"name": parts[0], "state": parts[1], "sub_state": parts[2] if len(parts) > 2 else "", "description": " ".join(parts[3:])})
    return units


def allowed_unit_details() -> list[dict[str, Any]]:
    details = []
    for unit in sorted(ALLOWED_UNITS):
        result = run(["systemctl", "show", unit, "--no-pager", "-p", "Id", "-p", "ActiveState", "-p", "SubState", "-p", "Description", "-p", "UnitFileState"], timeout=10)
        if not result["ok"]:
            details.append({"name": unit, "state": "not-found", "sub_state": "", "description": result.get("stderr", "")[:200]})
            continue
        values = {}
        for line in result["stdout"].splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key] = value
        details.append({
            "name": values.get("Id", unit),
            "state": values.get("ActiveState", "unknown"),
            "sub_state": values.get("SubState", ""),
            "description": values.get("Description", ""),
            "enabled": values.get("UnitFileState", ""),
        })
    return details


def pm2_status() -> dict[str, Any] | None:
    if not shutil.which("pm2"):
        return None
    result = run(["pm2", "list", "--json"], timeout=15)
    if not result["ok"]:
        return {"ok": False, "error": result.get("stderr", "")[:500]}
    try:
        processes = json.loads(result["stdout"])
        return {"ok": True, "process_count": len(processes), "processes": [
            {"name": p.get("name"), "status": p.get("pm2_env", {}).get("status"), "pid": p.get("pid")}
            for p in processes
        ]}
    except Exception:
        return {"ok": False, "error": "unparseable pm2 output"}


def docker_status() -> dict[str, Any] | None:
    if not shutil.which("docker"):
        return None
    result = run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=10)
    if not result["ok"]:
        return {"ok": False, "error": (result.get("stderr") or "docker not available")[:500]}
    count = run(["docker", "ps", "-q"], timeout=10)
    return {"ok": True, "server_version": result["stdout"].strip(), "running_containers": len(count["stdout"].splitlines()) if count["ok"] else None}


def ollama_status() -> dict[str, Any] | None:
    try:
        import urllib.request

        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        return {"ok": True, "models": [m.get("name") for m in data.get("models", [])][:50]}
    except Exception:
        return None


def collect_services() -> list[dict[str, Any]]:
    services = _parse_systemd_units()[:500]
    for detail in allowed_unit_details():
        if not any(s.get("name") == detail["name"] for s in services):
            services.append(detail)
    extras = []
    pm2 = pm2_status()
    if pm2:
        extras.append({"name": "pm2", "type": "manager", "state": "ok" if pm2.get("ok") else "error", "description": json.dumps(pm2)[:1000]})
    docker = docker_status()
    if docker:
        extras.append({"name": "docker", "type": "manager", "state": "ok" if docker.get("ok") else "error", "description": json.dumps(docker)[:1000]})
    ollama = ollama_status()
    if ollama:
        extras.append({"name": "ollama", "type": "manager", "state": "ok" if ollama.get("ok") else "error", "description": json.dumps(ollama)[:1000]})
    return services + extras


def _tail_lines(path: Path, lines: int, max_bytes: int = LOG_MAX_BYTES) -> tuple[list[str], int]:
    try:
        size = path.stat().st_size
        start = max(0, size - max_bytes)
        with path.open("rb") as handle:
            handle.seek(start)
            raw = handle.read()
        text = raw.decode("utf-8", "replace")
        if start > 0:
            text = text.split("\n", 1)[-1]
        lines_out = text.splitlines()[-lines:]
        return lines_out, max(0, size - len(raw.encode("utf-8", "replace")))
    except Exception as exc:
        return [f"<read error: {exc}>"], 0


def collect_logs() -> list[dict[str, Any]]:
    logs = []
    seen: set[str] = set()
    for pattern in LOG_FILES:
        for raw in glob.glob(pattern):
            path = Path(raw)
            if not path.is_file() or str(path) in seen:
                continue
            seen.add(str(path))
            if path.stat().st_size == 0:
                continue
            lines, offset = _tail_lines(path, LOG_LINES)
            logs.append({
                "file": str(path),
                "lines": lines[-LOG_LINES:],
                "next_offset": offset + sum(len(line.encode("utf-8", "replace")) + 1 for line in lines[-LOG_LINES:]),
                "size": path.stat().st_size,
                "mtime": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
            if sum(len(entry["lines"]) for entry in logs) >= LOG_LINES * 40:
                break
        if sum(len(entry["lines"]) for entry in logs) >= LOG_LINES * 40:
            break
    return logs


def _hermes_jobs() -> list[dict[str, Any]]:
    try:
        raw = json.loads(Path(HERMES_JOBS).read_text(encoding="utf-8"))
        jobs = raw.get("jobs", raw) if isinstance(raw, dict) else raw
        if not isinstance(jobs, list):
            return []
        out = []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            out.append({
                "id": job.get("id") or job.get("name"),
                "name": job.get("name") or job.get("id"),
                "schedule": job.get("schedule") or job.get("cron") or "",
                "paused": bool(job.get("paused", False)),
                "last_status": job.get("last_status") or job.get("state") or "",
                "last_error": job.get("last_error") or "",
                "next_run": job.get("next_run") or job.get("next_run_at") or "",
            })
        return out
    except Exception:
        return []


def collect_agents() -> list[dict[str, Any]]:
    agents: list[dict[str, Any]] = []
    if Path(BLOTTER_DB).exists():
        try:
            conn = sqlite3.connect(f"file:{BLOTTER_DB}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            for row in conn.execute(
                "SELECT agent_id,display_name,runtime,state,current_task,last_heartbeat_at,updated_at FROM agent_runtime_state"
            ):
                agents.append({
                    "agent_id": row["agent_id"],
                    "display_name": row["display_name"],
                    "runtime": row["runtime"],
                    "state": row["state"],
                    "current_task": row["current_task"],
                    "last_heartbeat_at": row["last_heartbeat_at"],
                })
            conn.close()
        except Exception as exc:
            agents.append({"agent_id": "blotter-db", "state": "error", "detail": str(exc)[:500]})
    jobs = _hermes_jobs()
    if jobs:
        agents.append({
            "agent_id": "hermes-cron",
            "display_name": "Hermes cron",
            "runtime": "hermes",
            "state": "ok" if not any(j.get("paused") for j in jobs) else "partial",
            "current_task": f"{len(jobs)} cron jobs",
            "last_heartbeat_at": None,
            "jobs": jobs[:200],
        })
    # Gateway liveness (port 49385) is useful on nodes that do not share the DB.
    try:
        with socket.create_connection(("127.0.0.1", 49385), timeout=2):
            gateway_state = "running"
    except OSError:
        gateway_state = "offline"
    agents.append({
        "agent_id": "hermes-gateway",
        "display_name": "Hermes gateway",
        "runtime": "hermes",
        "state": gateway_state,
        "current_task": "port 49385",
        "last_heartbeat_at": None,
    })
    return agents


def collect_all() -> dict[str, Any]:
    metrics = collect_metrics()
    return {
        **metrics,
        "hostname": metrics.get("hostname") or socket.gethostname(),
        "platform": metrics.get("platform") or platform.system().lower(),
        "ts": now_iso(),
        "collector_version": COLLECTOR_VERSION,
        "services": collect_services(),
        "logs": collect_logs(),
        "agents": collect_agents(),
        "capabilities": {
            "systemd": True,
            "pm2": shutil.which("pm2") is not None,
            "docker": shutil.which("docker") is not None,
            "ollama": ollama_status() is not None,
            "windows": platform.system() == "Windows",
            "scope": SCOPE,
            "file_roots": [str(p) for p in FILE_ROOTS],
            "log_files": LOG_FILES,
            "allowed_units": sorted(ALLOWED_UNITS),
        },
        "config": config(),
    }


# ---------------------------------------------------------------------------
# tasks


def _task_ok(payload: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "result": payload}


def task_health(params: dict[str, Any]) -> dict[str, Any]:
    return _task_ok({"metrics": collect_metrics(), "services": collect_services(), "agents": collect_agents(), "config": config()})


def task_service_status(params: dict[str, Any]) -> dict[str, Any]:
    unit = str(params.get("unit", ""))
    if not UNIT_RE.fullmatch(unit):
        raise CollectorError("invalid unit name")
    result = run(["systemctl", "show", unit, "--no-pager", "-p", "Id", "-p", "ActiveState", "-p", "SubState", "-p", "Description", "-p", "UnitFileState"], timeout=15)
    if not result["ok"]:
        return _task_ok({"unit": unit, "state": "not-found", "error": result.get("stderr", "")[:1000]})
    values = {}
    for line in result["stdout"].splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return _task_ok({"unit": values.get("Id", unit), "state": values.get("ActiveState", "unknown"), "sub_state": values.get("SubState", ""), "description": values.get("Description", ""), "enabled": values.get("UnitFileState", "")})


def task_service_action(params: dict[str, Any]) -> dict[str, Any]:
    unit = str(params.get("unit", ""))
    action = str(params.get("action", ""))
    if not UNIT_RE.fullmatch(unit):
        raise CollectorError("invalid unit name")
    if action not in {"start", "stop", "restart"}:
        raise CollectorError("action must be start, stop, or restart")
    if ALLOWED_UNITS and unit not in ALLOWED_UNITS:
        raise CollectorError(f"unit is not allowed on this node: {unit}")
    if SCOPE == "system" and HELPER and Path(HELPER).exists() and os.access(HELPER, os.X_OK):
        result = run(["sudo", "-n", HELPER, action, unit], timeout=30)
    elif SCOPE == "user":
        result = run(["systemctl", "--user", action, unit], timeout=30)
    else:
        result = run(["systemctl", action, unit], timeout=30)
    if not result["ok"]:
        return _task_ok({"unit": unit, "action": action, "ok": False, "error": result.get("stderr") or result.get("stdout") or "command failed", "privileged_required": "Permission denied" in (result.get("stderr") or "")})
    return _task_ok({"unit": unit, "action": action, "ok": True, "stdout": result.get("stdout", "")[-2000:], "stderr": result.get("stderr", "")[:2000]})


def task_log_tail(params: dict[str, Any]) -> dict[str, Any]:
    raw = str(params.get("file", ""))
    lines = max(1, min(int(params.get("lines", 200)), 2000))
    offset = max(0, int(params.get("offset", 0)))
    path = allowed_file(raw)
    if not path.is_file():
        raise CollectorError("not a file")
    size = path.stat().st_size
    offset = min(offset, size)
    with path.open("rb") as handle:
        handle.seek(offset)
        raw_lines = handle.read().decode("utf-8", "replace").splitlines()[-lines:]
    return _task_ok({"file": str(path), "lines": raw_lines, "next_offset": offset + sum(len(line.encode("utf-8", "replace")) + 1 for line in raw_lines), "size": size})


def task_file_list(params: dict[str, Any]) -> dict[str, Any]:
    raw = str(params.get("path", "/"))
    path = allowed_file(raw)
    if not path.exists():
        raise CollectorError("path does not exist")
    if path.is_file():
        return _task_ok({"path": str(path), "entries": [{"name": path.name, "path": str(path), "type": "file", "size": path.stat().st_size, "mtime": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}]})
    entries = []
    try:
        for child in sorted(path.iterdir(), key=lambda p: p.name.lower()):
            if denied_path(child):
                continue
            try:
                stat = child.stat()
            except OSError:
                continue
            entries.append({
                "name": child.name,
                "path": str(child),
                "type": "directory" if child.is_dir() else "file",
                "size": stat.st_size if not child.is_dir() else None,
                "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
    except OSError as exc:
        raise CollectorError(str(exc)) from exc
    return _task_ok({"path": str(path), "entries": entries[:1000]})


def task_file_read(params: dict[str, Any]) -> dict[str, Any]:
    raw = str(params.get("path", ""))
    limit = max(1, min(int(params.get("limit", 40000)), 200000))
    path = allowed_file(raw)
    if not path.is_file():
        raise CollectorError("not a file")
    if path.stat().st_size > 20_000_000:
        raise CollectorError("file too large to preview")
    text = path.read_text(encoding="utf-8", errors="replace")
    return _task_ok({"path": str(path), "content": text[:limit], "truncated": len(text) > limit, "size": path.stat().st_size})


def task_support_summary(params: dict[str, Any]) -> dict[str, Any]:
    if not Path(BLOTTER_DB).exists():
        raise CollectorError(f"blotter database not found: {BLOTTER_DB}")
    conn = sqlite3.connect(f"file:{BLOTTER_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        counts = {"total": 0, "pending_review": 0, "missing_discord": 0, "stale_pending_review": 0}
        counts["total"] = conn.execute("SELECT COUNT(*) c FROM support_tickets").fetchone()["c"]
        counts["pending_review"] = conn.execute("SELECT COUNT(*) c FROM support_tickets WHERE status='pending_review'").fetchone()["c"]
        counts["missing_discord"] = conn.execute("SELECT COUNT(*) c FROM support_tickets WHERE status='pending_review' AND discord_notified_at IS NULL").fetchone()["c"]
        counts["stale_pending_review"] = conn.execute("SELECT COUNT(*) c FROM support_tickets WHERE status='pending_review' AND created_at < datetime('now','-60 minutes')").fetchone()["c"]
        latest = [dict(r) for r in conn.execute(
            "SELECT id,channel,sender_handle,category,status,created_at,discord_notified_at,draft_reply "
            "FROM support_tickets WHERE status='pending_review' ORDER BY created_at DESC LIMIT 20"
        )]
        return _task_ok({"counts": counts, "latest": latest, "blotter_db": BLOTTER_DB})
    finally:
        conn.close()


def task_content_dryrun(params: dict[str, Any]) -> dict[str, Any]:
    hours = max(1, min(int(params.get("hours", 24)), 24 * 365))
    script = PIPELINE / "content_digest.py"
    if not script.exists():
        raise CollectorError("content_digest.py not found")
    result = run([sys.executable, str(script), "--hours", str(hours), "--dry-run"], timeout=60, env={**os.environ, "MB_DB_PATH": BLOTTER_DB})
    return _task_ok({"ok": result["ok"], "stdout": result.get("stdout", "")[-50000:], "stderr": result.get("stderr", "")[:5000]})


def task_watchdog_dryrun(params: dict[str, Any]) -> dict[str, Any]:
    script = PIPELINE / "fleet_watchdog.py"
    if not script.exists():
        raise CollectorError("fleet_watchdog.py not found")
    result = run([sys.executable, str(script), "--dry-run"], timeout=90, env={**os.environ, "MB_DB_PATH": BLOTTER_DB})
    return _task_ok({"ok": result["ok"], "stdout": result.get("stdout", "")[-50000:], "stderr": result.get("stderr", "")[:5000]})


TASK_FUNCS = {
    "health": task_health,
    "service_status": task_service_status,
    "service_action": task_service_action,
    "log_tail": task_log_tail,
    "file_list": task_file_list,
    "file_read": task_file_read,
    "support_summary": task_support_summary,
    "content_dryrun": task_content_dryrun,
    "watchdog_dryrun": task_watchdog_dryrun,
}
UNIT_RE = re.compile(r"^[A-Za-z0-9@._:+-]{1,120}$")


def execute_task(task: dict[str, Any]) -> dict[str, Any]:
    task_type = str(task.get("type", ""))
    params = task.get("params") if isinstance(task.get("params"), dict) else {}
    func = TASK_FUNCS.get(task_type)
    if func is None:
        return {"id": task.get("id"), "status": "denied", "error": f"unsupported task type: {task_type}"}
    try:
        result = func(params)
        return {"id": task.get("id"), "status": "succeeded", "result": result}
    except CollectorError as exc:
        return {"id": task.get("id"), "status": "denied", "error": str(exc)}
    except Exception as exc:
        return {"id": task.get("id"), "status": "failed", "error": f"{type(exc).__name__}: {exc}"}


def register() -> dict[str, Any]:
    payload = {
        "label": socket.gethostname(),
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "collector_version": COLLECTOR_VERSION,
        "capabilities": {"systemd": True, "pm2": shutil.which("pm2") is not None, "docker": shutil.which("docker") is not None, "ollama": ollama_status() is not None},
        "config": config(),
    }
    response = http("POST", "/api/agent/register", payload, TOKEN)
    if not response.get("ok"):
        raise CollectorError(response.get("error") or "registration failed")
    return response


def heartbeat() -> dict[str, Any]:
    payload = collect_all()
    response = http("POST", "/api/agent/heartbeat", payload, TOKEN)
    if not response.get("ok"):
        raise CollectorError(response.get("error") or "heartbeat failed")
    return response


def fetch_tasks() -> list[dict[str, Any]]:
    response = http("GET", "/api/agent/jobs", token=TOKEN)
    if not isinstance(response, dict):
        return []
    return response.get("tasks", [])


def post_result(result: dict[str, Any]) -> None:
    http("POST", "/api/agent/job/result", result, TOKEN)


def main() -> int:
    global POLL_SECONDS
    parser = argparse.ArgumentParser(description="fleet-panel node collector")
    parser.add_argument("--once", action="store_true", help="register/heartbeat and process queued tasks once, then exit")
    parser.add_argument("--interval", type=int, default=POLL_SECONDS, help="heartbeat interval seconds")
    args = parser.parse_args()
    if not NODE_ID or not TOKEN:
        print("FLEET_NODE_ID and FLEET_TOKEN must be set", file=sys.stderr)
        return 2
    POLL_SECONDS = max(5, args.interval)
    try:
        register()
        print(f"registered {NODE_ID} with {HUB_URL_DEFAULT}", flush=True)
        if args.once:
            for task in fetch_tasks():
                post_result(execute_task(task))
            return 0
        last_heartbeat = 0.0
        while True:
            try:
                if time.time() - last_heartbeat >= POLL_SECONDS:
                    heartbeat()
                    last_heartbeat = time.time()
                for task in fetch_tasks():
                    post_result(execute_task(task))
            except CollectorError as exc:
                print(f"collector error: {exc}", file=sys.stderr, flush=True)
            time.sleep(2)
    except KeyboardInterrupt:
        return 0
    except CollectorError as exc:
        print(f"fatal: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())