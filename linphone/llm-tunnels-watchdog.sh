#!/bin/bash
# LLM tunnels watchdog (Hatch VM -> Azure), for the Linphone SIP bot.
# Runs from the Hatch VM. Keeps reverse tunnels alive so the Azure
# bot can reach the LLM gateways on the Hatch VM:
#   Azure 127.0.0.1:18452 <- Hatch VM 127.0.0.1:8452  (FreePi, chain link 1)
#   Azure 127.0.0.1:18453 <- Hatch VM 127.0.0.1:10087 (DeepAI, chain link 2)
#   via: ssh -N -R 127.0.0.1:<azure-port>:127.0.0.1:<hatch-port> azureuser@20.189.117.25
# (Same pattern as tunnel-watchdog.sh in live/, which carries the
# 18092 live-server tunnel. This one is separate on purpose.)
# Renamed from freepi-tunnel-watchdog.sh (2026-11-30): it now guards
# both LLM tunnels, not just FreePi. The old filename is gone; the
# loop that runs it every 60 s is the same.
#
# Run once to start missing tunnels, or loop it:
#   while true; do ./llm-tunnels-watchdog.sh; sleep 60; done
# Logs to freepi-tunnel-watchdog.log next to this script (kept name
# so the existing loop's log path still works).
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/freepi-tunnel-watchdog.log"
SSH_KEY="/home/hatch/.ssh/id_ed25519"
KNOWN_HOSTS="/home/hatch/.ssh/known_hosts"
PROXY="python3 /home/hatch/workspace/orchestrator/ssh-proxy.py %h %p"
REMOTE="azureuser@20.189.117.25"

log() { echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') llm-tunnel: $*" >> "$LOG"; }

check_tunnel() {
    local azure_port="$1" hatch_port="$2" name="$3"
    local pattern="ssh -N -R 127.0.0.1:${azure_port}:127.0.0.1:${hatch_port}"
    # 1) Is the tunnel ssh process alive?
    if ! pgrep -f "$pattern" >/dev/null 2>&1; then
        log "$name tunnel ssh process NOT found — starting"
        pkill -f "$pattern" 2>/dev/null
        sleep 1
        setsid nohup ssh -N -R "127.0.0.1:${azure_port}:127.0.0.1:${hatch_port}" \
            -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
            -o ExitOnForwardFailure=yes \
            -o ConnectTimeout=20 \
            -i "$SSH_KEY" -o UserKnownHostsFile="$KNOWN_HOSTS" \
            -o ProxyCommand="$PROXY" \
            "$REMOTE" >> "$LOG" 2>&1 < /dev/null &
        log "$name tunnel ssh started pid $!"
        return 0
    fi
    # 2) Process alive, but is the Azure-side forward listening?
    if ! ssh -o ConnectTimeout=15 -o BatchMode=yes \
            -i "$SSH_KEY" -o UserKnownHostsFile="$KNOWN_HOSTS" \
            -o ProxyCommand="$PROXY" \
            "$REMOTE" "ss -tln | grep -q '127.0.0.1:${azure_port}'" 2>/dev/null; then
        log "Azure ${azure_port} NOT listening despite live ssh process - restarting $name tunnel"
        pkill -f "$pattern" 2>/dev/null
        sleep 1
        setsid nohup ssh -N -R "127.0.0.1:${azure_port}:127.0.0.1:${hatch_port}" \
            -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
            -o ExitOnForwardFailure=yes \
            -o ConnectTimeout=20 \
            -i "$SSH_KEY" -o UserKnownHostsFile="$KNOWN_HOSTS" \
            -o ProxyCommand="$PROXY" \
            "$REMOTE" >> "$LOG" 2>&1 < /dev/null &
        log "$name tunnel ssh restarted pid $!"
        return 0
    fi
    log "$name tunnel OK"
}

# 0) Are the gateways the tunnels point at actually alive? A tunnel
#    to a dead gateway is useless — on 2026-11-30 03:02 IST the
#    DeepAI gateway (127.0.0.1:10087) was down while its tunnel was
#    "OK", so every turn failed route 1+2 and fell back, ~9 s/turn.
#    Restart a dead gateway via the orchestrator's ensure_* (fast
#    no-op when healthy).
if ! curl -fsS --max-time 3 "http://127.0.0.1:8452/v1/models" >/dev/null 2>&1; then
    log "freepi gateway 8452 not answering — ensure_freepi"
    python3 -c "import sys; sys.path.insert(0, '/home/hatch/workspace/orchestrator'); import client; client.ensure_freepi(wait_s=20)" >> "$LOG" 2>&1 || true
fi
if ! curl -fsS --max-time 3 "http://127.0.0.1:10087/ping" >/dev/null 2>&1; then
    log "deepai gateway 10087 not answering — ensure_deepai"
    python3 -c "import sys; sys.path.insert(0, '/home/hatch/workspace/orchestrator'); import client; client.ensure_deepai(wait_s=20)" >> "$LOG" 2>&1 || true
fi

check_tunnel 18452 8452 "freepi"
check_tunnel 18453 10087 "deepai"
