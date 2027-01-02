#!/usr/bin/env bash
# Start the platform backend and frontend:
#   platform backend  :8000    platform frontend :5173 (auto-shifts if taken)
# Ports are overridable: PLATFORM_API_PORT / PLATFORM_UI_PORT
# Both servers listen on loopback only, like ./start.py. The Vite development server is
# not meant for a network; from another machine, use an SSH or SSM port forward. Set
# LAUNCHPAD_HOST (frontend) / LAUNCHPAD_API_HOST (backend) to bind another address.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLATFORM_API_PORT="${PLATFORM_API_PORT:-8000}"
PLATFORM_UI_PORT="${PLATFORM_UI_PORT:-5173}"
UI_HOST="${LAUNCHPAD_HOST:-127.0.0.1}"
API_HOST="${LAUNCHPAD_API_HOST:-127.0.0.1}"

# The same refusal as ./start.py: no console without a password on a reachable address.
(cd "$ROOT/backend" && uv run python - "$ROOT" "$UI_HOST" "$API_HOST" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
import start

try:
    start._check_console_is_protected(sys.argv[2:])
except start.LaunchError as exc:
    sys.exit(f"Error: {exc}")
PY
)

# The frontend forwards /api to the backend started here, also on another port or address.
case "$API_HOST" in
  0.0.0.0) API_TARGET=127.0.0.1 ;;
  ::) API_TARGET="[::1]" ;;
  *:*) API_TARGET="[$API_HOST]" ;;
  *) API_TARGET="$API_HOST" ;;
esac
export LAUNCHPAD_API="${LAUNCHPAD_API:-http://$API_TARGET:$PLATFORM_API_PORT}"

cleanup() { kill 0 2>/dev/null || true; }
trap cleanup EXIT

(cd "$ROOT/backend" && uv run uvicorn app.main:app --reload --host "$API_HOST" --port "$PLATFORM_API_PORT") &
(cd "$ROOT/frontend" && npm run dev -- --host "$UI_HOST" --port "$PLATFORM_UI_PORT") &

wait
