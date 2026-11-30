#!/bin/bash
# Dial Prateek on Linphone (outbound test call).
# ONLY run at a test time Prateek has agreed to.
# Usage: ./dial.sh [linphone-username]   (default: PRATEEK_SIP_USER)
set -e
cd "$(dirname "$0")"
if [ ! -f linphone.env ]; then
  echo "linphone.env missing — copy config.example.env to linphone.env first (see README)."
  exit 1
fi
./venv/bin/python sip_bot.py --dial "${1:-}"
