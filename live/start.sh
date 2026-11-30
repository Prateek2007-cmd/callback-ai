#!/bin/bash
# Start the Luffy Call LIVE voice server on 127.0.0.1:8092.
# Reads the Bearer token from ~/workspace/luffy-call/secret (never printed).
# Stop with Ctrl-C, or: pkill -f "python server.py" (from this dir).
set -e
cd "$(dirname "$0")"
if [ ! -d venv ]; then
  echo "venv missing — create it first: python3 -m venv venv && ./venv/bin/pip install -r requirements.txt"
  exit 1
fi
exec ./venv/bin/python server.py
