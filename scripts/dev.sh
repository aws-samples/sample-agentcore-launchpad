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

cleanup() { kill 0 2>/dev/null || true; }
trap cleanup EXIT

(cd "$ROOT/backend" && uv run uvicorn app.main:app --reload --host "$API_HOST" --port "$PLATFORM_API_PORT") &
(cd "$ROOT/frontend" && npm run dev -- --host "$UI_HOST" --port "$PLATFORM_UI_PORT") &

wait
