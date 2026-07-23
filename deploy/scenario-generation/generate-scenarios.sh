#!/usr/bin/env bash
# Monthly scenario generation, run by the systemd timer.
#
# Writes new, vetted drafts into scenarios/drafts/. It never touches the live
# set: a human reviews each draft and moves the good ones up into scenarios/.
# The API key and any SIM_* settings come from the systemd unit's environment,
# the same way the main service gets them.
set -euo pipefail

APP_DIR="${APP_DIR:-/home/project/ticket-tracker}"
COUNT="${SCENARIO_COUNT:-3}"

cd "$APP_DIR"

# Prefer the virtualenv Python (it has the provider SDK); fall back to system
# Python, where generation is unavailable and the script exits cleanly.
PYTHON="$APP_DIR/.venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"

echo "$(date -Is)  generating $COUNT scenario(s) into scenarios/drafts/"
exec "$PYTHON" -m sim.generate --count "$COUNT"
