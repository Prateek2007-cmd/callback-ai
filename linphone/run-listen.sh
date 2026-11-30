#!/bin/bash
# Listen for inbound Linphone calls from Prateek.
#
# One process serves MANY calls: after a call ends the bot stays
# registered and waits for the next one (the greeting resets per
# call — see _reset_for_next_call in sip_bot.py). This loop is only
# a crash safety net now, NOT a per-call restart: the old per-call
# restart left a ~13 s registration gap in which Prateek's Linphone
# app said "user has not been found" (2026-11-29).
# Ctrl-C to stop for good.
# Usage: ./run-listen.sh
set -e
cd "$(dirname "$0")"
if [ ! -f linphone.env ]; then
  echo "linphone.env missing — copy config.example.env to linphone.env first (see README)."
  exit 1
fi
while true; do
  echo "[$(date '+%H:%M:%S')] starting Linphone listener..."
  ./venv/bin/python sip_bot.py || echo "[$(date '+%H:%M:%S')] bot exited (code $?)"
  echo "[$(date '+%H:%M:%S')] restarting in 1s (Ctrl-C to stop)..."
  sleep 1
done
