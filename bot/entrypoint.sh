#!/usr/bin/env bash
set -e

# Start local bgutil PO Token HTTP server on 127.0.0.1:4416 (only inside container)
if [ -f "/opt/bgutil/server/build/main.js" ]; then
  echo "[ENTRYPOINT] Starting bgutil PO Token server on 127.0.0.1:4416..."
  node /opt/bgutil/server/build/main.js --host 127.0.0.1 --port 4416 &
  sleep 2
fi

# Start Telegram Bot + Mini App web server
exec python /app/main.py
