#!/bin/bash
# Luffy Call live-relay tunnel watchdog (this VM -> Azure).
# Runs every minute from root cron. Checks the reverse tunnel is alive and
# restarts it if dead. Logs to tunnel-watchdog.log next to this script.
#
# Tunnel: this VM 127.0.0.1:8092 (live voice server) <- Azure 127.0.0.1:18092
#   via: ssh -N -R 127.0.0.1:18092:127.0.0.1:8092 azureuser@20.189.117.25
#   (through the egress proxy helper ssh-proxy.py; see RELAY.md)
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/tunnel-watchdog.log"
LOCK="$DIR/tunnel-watchdog.lock"
SSH_KEY="/home/hatch/.ssh/id_ed25519"
KNOWN_HOSTS="/home/hatch/.ssh/known_hosts"
PROXY="python3 /home/hatch/workspace/orchestrator/ssh-proxy.py %h %p"
REMOTE="azureuser@20.189.117.25"
PATTERN="ssh -N -R 127.0.0.1:18092:127.0.0.1:8092"

log() { echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: $*" >> "$LOG"; }

start_tunnel() {
    log "starting tunnel"
    # Kill any stale tunnel ssh first (same -R signature, not probe ssh).
    pkill -f "$PATTERN" 2>/dev/null
    sleep 1
    setsid nohup ssh -N -R 127.0.0.1:18092:127.0.0.1:8092 \
        -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
        -o ExitOnForwardFailure=yes \
        -o ConnectTimeout=20 \
        -i "$SSH_KEY" -o UserKnownHostsFile="$KNOWN_HOSTS" \
        -o ProxyCommand="$PROXY" \
        "$REMOTE" >> "$LOG" 2>&1 < /dev/null &
    log "tunnel ssh started pid $!"
}

# 1) Is the tunnel ssh process alive?
if ! pgrep -f "$PATTERN" >/dev/null 2>&1; then
    log "tunnel ssh process NOT found"
    start_tunnel
    exit 0
fi

# 2) Process alive, but is the Azure-side forward actually listening?
#    Cheap probe: one short ssh that asks Azure if 18092 is bound.
if ! ssh -o ConnectTimeout=15 -o BatchMode=yes \
        -i "$SSH_KEY" -o UserKnownHostsFile="$KNOWN_HOSTS" \
        -o ProxyCommand="$PROXY" \
        "$REMOTE" 'ss -tln | grep -q "127.0.0.1:18092"' 2>/dev/null; then
    log "Azure 18092 NOT listening despite live ssh process - restarting tunnel"
    start_tunnel
    exit 0
fi

log "tunnel OK"
