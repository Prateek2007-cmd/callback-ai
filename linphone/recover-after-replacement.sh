#!/bin/bash
# Luffy Call / Linphone auto-recovery after a Hatch VM replacement.
# Lives in ~/workspace (persists across VM replacements); /etc does NOT.
# Run every few minutes by the runtime cron job "luffy-call-auto-recovery".
# Idempotent: safe to run when everything is already healthy.
# What it restores:
#   1. systemd timer units in /etc/systemd/system (wiped on every VM
#      replacement) from the copies in luffy-call/linphone/systemd/
#   2. the LLM tunnels (FreePi 18452 + DeepAI 18453) via the watchdog
#   3. the live-server tunnel (18092) + live server (8092) via their watchdogs
#   4. the FreePi / DeepAI gateways on this VM if they are down
# It does NOT restart the Azure Linphone bot unless it is inactive or
# unregistered — never interrupt a live call.
set -u
DIR="/home/hatch/workspace/luffy-call/linphone"
LIVE="/home/hatch/workspace/luffy-call/live"
LOG="$DIR/recovery.log"
az() {
  ssh -o UserKnownHostsFile=/home/hatch/.ssh/known_hosts \
      -o ProxyCommand="python3 /home/hatch/workspace/orchestrator/ssh-proxy.py %h %p" \
      -i /home/hatch/.ssh/id_ed25519 azureuser@20.189.117.25 "$@"
}
log() { echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') recovery: $*" >> "$LOG"; }

# 1) Timer units (only if missing or different)
changed=0
for f in "$DIR"/systemd/*.service "$DIR"/systemd/*.timer; do
  base=$(basename "$f")
  if ! cmp -s "$f" "/etc/systemd/system/$base" 2>/dev/null; then
    cp "$f" "/etc/systemd/system/$base" && changed=1 && log "restored /etc/systemd/system/$base"
  fi
done
if [ "$changed" = 1 ]; then
  systemctl daemon-reload
  systemctl enable --now llm-tunnels-watchdog.timer luffy-call-tunnel-watchdog.timer luffy-call-server-watchdog.timer >> "$LOG" 2>&1
  log "timers re-enabled after restore"
fi

# 2) + 3) Run the watchdogs once (they no-op when healthy)
"$DIR/llm-tunnels-watchdog.sh" >> "$LOG" 2>&1 || log "llm-tunnels watchdog failed"
"$LIVE/tunnel-watchdog.sh" >> "$LOG" 2>&1 || log "live tunnel watchdog failed"
"$LIVE/server-watchdog.sh" >> "$LOG" 2>&1 || log "live server watchdog failed"

# 4) Gateways on this VM (fast no-op when healthy)
python3 -c "import sys; sys.path.insert(0, '/home/hatch/workspace/orchestrator'); import client; client.ensure_freepi(wait_s=20)" >> "$LOG" 2>&1 || log "ensure_freepi failed"
python3 -c "import sys; sys.path.insert(0, '/home/hatch/workspace/orchestrator'); import client; client.ensure_deepai(wait_s=20)" >> "$LOG" 2>&1 || log "ensure_deepai failed"

# 5) Azure side: tunnels responding + bot registered; restart bot ONLY if dead
tunnels_ok=1
az 'curl -fsS -m 5 http://127.0.0.1:18452/v1/models >/dev/null && curl -fsS -m 5 http://127.0.0.1:18453/v1/models >/dev/null' >> "$LOG" 2>&1 || { tunnels_ok=0; log "Azure LLM tunnels NOT responding"; }
bot=$(az 'systemctl is-active luffy-linphone' 2>/dev/null)
if [ "$bot" != "active" ]; then
  log "Azure bot is '$bot' — restarting luffy-linphone"
  az 'sudo systemctl restart luffy-linphone' >> "$LOG" 2>&1
else
  log "Azure bot active, tunnels_ok=$tunnels_ok"
fi
echo "recovery done: timers_changed=$changed tunnels_ok=$tunnels_ok azure_bot=$bot"
