#!/usr/bin/env bash
# Run the Blotter fleet supervisor from any cwd.
set -euo pipefail
cd /opt/montanablotter
exec ./venv/bin/python3 -m services.agents.supervisor "$@"