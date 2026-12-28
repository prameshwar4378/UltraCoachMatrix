#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "=== UltraCoachMatrix WhatsApp Bridge Setup & Start ==="

if ! command -v node >/dev/null 2>&1; then
  echo "[ERROR] Node.js 20.19+ is required. Install Node.js 22/24 LTS first."
  exit 1
fi

PYTHON_BIN="python3"
if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
  PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
elif [[ -x "$ROOT_DIR/venv/bin/python" ]]; then
  PYTHON_BIN="$ROOT_DIR/venv/bin/python"
fi

echo "[1/3] Ensuring shared .env config..."
"$PYTHON_BIN" "$ROOT_DIR/manage.py" init_whatsapp_bridge

echo "[2/3] Installing production Node.js dependencies..."
cd "$SCRIPT_DIR"
if [[ -f package-lock.json ]]; then
  npm ci --omit=dev
else
  npm install --omit=dev
fi

echo "[3/3] Starting WhatsApp Bridge (reads ../.env automatically)..."
if command -v pm2 >/dev/null 2>&1; then
  if pm2 describe ucm-whatsapp-bridge >/dev/null 2>&1; then
    pm2 restart ucm-whatsapp-bridge --update-env
  else
    pm2 start server.js --name ucm-whatsapp-bridge
  fi
  pm2 save
  echo "Started under PM2 as 'ucm-whatsapp-bridge'."
  echo "Remember to restart Gunicorn once if .env was updated."
else
  echo "PM2 not found; starting in foreground (ideal for systemd)."
  exec node server.js
fi
