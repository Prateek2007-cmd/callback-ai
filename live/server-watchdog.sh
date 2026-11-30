#!/bin/bash
# Watchdog for the Luffy Call LIVE voice server (this VM).
# Run every minute from cron: if :8092 does not answer /health, start it.
# The server logs to ~/workspace/luffy-call/live/server.log.
# It never prints the Bearer token (server.py reads it from the secret file).
set -u
DIR="$HOME/workspace/luffy-call/live"
# Timed callbacks (v2.2): fire due "ring me in N minutes" jobs.
# Runs every minute from the same cron as this watchdog. Backgrounded
# so a slow ring (TTS + scp + API) never blocks the health check.
# check_callbacks.py is flock-guarded and idempotent. Its stdout goes
# to /dev/null because log() already appends to callbacks.log itself.
(setsid nohup python3 "$DIR/check_callbacks.py" > /dev/null 2>&1 &)
# FreePi proxy (v2.2.1): the live brain. It died with the VM too and
# nothing restarted it — a 05:35 call summary failed on it. ensure_freepi
# is a fast no-op when healthy, starts the proxy when it is not.
python3 -c "import sys; sys.path.insert(0, '$HOME/workspace/orchestrator'); import client; client.ensure_freepi(wait_s=20)" >> "$DIR/server.log" 2>&1 || true
if curl -fsS --max-time 5 "http://127.0.0.1:8092/health" >/dev/null 2>&1; then
  exit 0
fi
# Port busy but unhealthy? Only start if nothing listens on 8092.
if (command -v ss >/dev/null 2>&1 && ss -ltn 2>/dev/null | grep -q ":8092 ") ||
   (command -v fuser >/dev/null 2>&1 && fuser 8092/tcp >/dev/null 2>&1); then
  exit 0
fi
cd "$DIR" || exit 1
# setsid (not plain nohup): a nohup-only start dies with the exec
# session that spawned it; setsid detaches fully, like the tunnel
# watchdog already does. Proven by the 2026-11-29 10:20 recovery.
setsid nohup ./start.sh >> server.log 2>&1 < /dev/null &
