# UltraCoachMatrix Multi-Tenant WhatsApp Bridge Sidecar

This standalone Node.js service powers **individual WhatsApp Web QR logins per institute** using isolated `@whiskeysockets/baileys` auth folders (`sessions/<session_key>/`).

`server.js` **automatically loads `WHATSAPP_BRIDGE_API_KEY` and port from Django's root `.env`** (`../.env`), so you never have to copy-paste secrets between two places!

## Local (Windows) — One Click
Double-click **`start_whatsapp_bridge.bat`** in the project root. It automatically:
1. Generates & writes `WHATSAPP_BRIDGE_*` into `.env` (only if missing — never overwrites existing keys).
2. Runs `npm install` on first launch.
3. Starts the bridge server on `http://127.0.0.1:3100`.

If `.env` was updated for the first time, restart `python manage.py runserver` once, then open `http://127.0.0.1:8000/institute/whatsapp/`.

## Production (Linux VPS) — One Command
```bash
chmod +x whatsapp_bridge_service/start_production.sh
./whatsapp_bridge_service/start_production.sh
```
That automatically:
1. Ensures `WHATSAPP_BRIDGE_URL` and a strong random `WHATSAPP_BRIDGE_API_KEY` exist in `.env`.
2. Installs production Node.js dependencies (`--omit=dev`).
3. Starts/restarts `ucm-whatsapp-bridge` under **PM2** (or runs in foreground if PM2 is not installed).

Then restart Gunicorn once if `.env` was newly updated.

### Alternative: systemd
Copy `ucm-whatsapp-bridge.service` to `/etc/systemd/system/ucm-whatsapp-bridge.service`, adjust paths/user if needed, then run:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ucm-whatsapp-bridge
```

## Security Notes
- Keep `WHATSAPP_BRIDGE_HOST=127.0.0.1` (never expose port `3100` publicly).
- Never commit `sessions/` or `node_modules/` (already ignored by `.gitignore`).
- For high-volume official broadcasts, `BridgeClient` in Django can later be swapped to Meta's official WhatsApp Business Cloud API without changing templates, logs, or triggers.
