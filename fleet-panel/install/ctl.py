#!/usr/bin/env python3
"""Root helper for fleet-panel service actions.

Installed by install-privileged-helper.sh.  The sudoers rule allows the panel
user to run this helper, but the helper re-validates every unit/action against
/etc/fleet-panel/allowed_units and never invokes a shell.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ALLOWED_FILE = Path("/etc/fleet-panel/allowed_units")
LOG_FILE = Path("/var/log/fleet-panel/ctl.log")
UNIT_RE = re.compile(r"^[A-Za-z0-9@._:+-]{1,120}$")
ACTIONS = {"status", "start", "stop", "restart"}


def load_allowed() -> set[str]:
    try:
        return {line.strip() for line in ALLOWED_FILE.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")}
    except FileNotFoundError:
        return set()


def log(message: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} uid={os.getuid()} user={os.environ.get('SUDO_USER', '')} {message}\n")
    except OSError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="fleet-panel root service helper")
    parser.add_argument("action", choices=sorted(ACTIONS))
    parser.add_argument("unit")
    args = parser.parse_args()
    if not UNIT_RE.fullmatch(args.unit):
        print("invalid unit name", file=sys.stderr)
        return 2
    allowed = load_allowed()
    if args.unit not in allowed:
        print(f"unit not allowed: {args.unit}", file=sys.stderr)
        log(f"DENY {args.action} {args.unit}")
        return 3
    if args.action == "status":
        result = subprocess.run(["systemctl", "status", "--no-pager", args.unit], capture_output=True, text=True, timeout=20, check=False)
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        log(f"STATUS {args.unit} rc={result.returncode}")
        return result.returncode
    result = subprocess.run(["systemctl", args.action, args.unit], capture_output=True, text=True, timeout=60, check=False)
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    log(f"{args.action.upper()} {args.unit} rc={result.returncode}")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())