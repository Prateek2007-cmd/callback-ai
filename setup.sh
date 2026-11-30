#!/usr/bin/env bash
# Run from any directory. The venv and config live beside the SIP bot.
set -eu
cd -- "$(dirname -- "$0")/linphone"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

case "${1:-}" in
    --init)
        umask 077
        if [[ ! -e linphone.env ]]; then
            (set -C; cat config.example.env > linphone.env) ||
                fail "Could not create linphone.env. Check directory permissions."
        fi
        if [[ ! -e llm-keys.env ]]; then
            (set -C; printf '%s\n' OPENAI_API_KEY= OPENAI_BASE_URL= OPENAI_MODEL= > llm-keys.env) ||
                fail "Could not create llm-keys.env. Check directory permissions."
        fi
        printf '%s\n' "Edit linphone/linphone.env and linphone/llm-keys.env, then rerun setup."
        exit 0
        ;;
    ""|--demo) ;;
    *) fail "Use ./setup.sh, ./setup.sh --init or ./setup.sh --demo." ;;
esac

python_cmd="${PYTHON:-python3}"
"$python_cmd" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null ||
    fail "Python 3.12 or newer is required. Install it and rerun with PYTHON=python3.12."

"$python_cmd" - "${1:-}" <<'PY'
import sys
from pathlib import Path

from config import Config, load_env_file

def fail(message):
    sys.exit(message)

try:
    if not Path("linphone.env").is_file():
        fail("Missing linphone/linphone.env. Run ./setup.sh --init and fill it in.")
    config = Config()
    missing = config.missing()
    if missing:
        fail("Fill in these fields in linphone/linphone.env: " + ", ".join(missing))
    if config.get("SIP_TRANSPORT") not in ("udp", "tcp", "tls"):
        fail("Set SIP_TRANSPORT in linphone/linphone.env to udp, tcp or tls.")
    if sys.argv[1] == "--demo":
        keys = load_env_file(Path("llm-keys.env"))
        required = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")
        missing = [key for key in required if not keys.get(key)]
        if missing:
            fail("Fill in these fields in linphone/llm-keys.env: " + ", ".join(missing))
except (OSError, UnicodeError):
    fail("Cannot read the config. Check permissions and save the env files as UTF-8.")
PY

if [[ "${1:-}" == "--demo" ]] && ! command -v ffmpeg >/dev/null; then
    fail "The demo needs FFmpeg for Edge TTS. Install ffmpeg with your system package manager."
fi

if [[ ! -x venv/bin/python ]]; then
    "$python_cmd" -m venv venv >/dev/null 2>&1 ||
        fail "Could not create the venv. Install your Python's venv support and check directory permissions."
fi
venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null ||
    fail "The existing linphone/venv needs Python 3.12 or newer. Move it aside and rerun setup."
printf '%s\n' "Installing Linphone dependencies…"
venv/bin/python -m pip install -r requirements.txt >/dev/null 2>&1 ||
    fail "Dependency installation failed. Check package network access, wheel support and disk space."
printf '%s\n' "Setup complete. The SIP bot is linphone/venv/bin/python linphone/sip_bot.py."
[[ "${1:-}" == "--demo" ]] || exit 0

# Use the shipped service and run its existing watcher in this terminal.
# A runtime unit lasts only for this demo (or until reboot).
service=luffy-linphone.service
unit="/run/systemd/system/$service"
account="$(id -un)"
checkout="$PWD"
# The template contains unquoted systemd paths and sed replacement strings.
[[ "$checkout" =~ ^/[a-zA-Z0-9_./-]+$ && "$account" =~ ^[a-zA-Z0-9_-]+$ && "$account" != root ]] ||
    fail "Run the demo as a non-root user from a path without spaces or special characters."
[[ "$(systemctl show -p LoadState --value "$service" 2>/dev/null)" == "not-found" ]] ||
    fail "The demo needs systemd and a free luffy-linphone.service name. Use a fresh Linux host or the existing service."
sudo -v || fail "The demo needs sudo to start and stop its temporary systemd service."
template="$(mktemp)"
cleanup() {
    rm -f -- "$template"
    if [[ "${installed:-}" == yes ]]; then
        sudo systemctl stop "$service" && sudo rm -f -- "$unit" && sudo systemctl daemon-reload ||
            printf '%s\n' "Could not remove the demo service. Stop luffy-linphone and remove its unit from /run/systemd/system." >&2
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
sed -e "s|/home/azureuser/luffy-linphone|$checkout|g" \
    -e "s/^User=azureuser$/User=$account/" "$service" > "$template" ||
    fail "Could not prepare the demo service. Check the service template."
sudo install -m 644 -- "$template" "$unit" ||
    fail "Could not install the demo service. Check sudo access."
installed=yes
sudo systemctl daemon-reload && sudo systemctl start "$service" ||
    fail "Could not start the demo listener. Check systemd and sudo access."
printf '%s\n' "Watch linphone/service.log for registration. Ctrl-C ends the demo."
while true; do
    sudo -v || fail "Could not renew sudo access. Restart the demo from an administrator terminal."
    CALLBACK_WATCHER_ENABLED=1 venv/bin/python callback_watcher.py --once ||
        fail "Callback watcher failed. Check linphone.env, systemd and callback log permissions."
    sleep 60
done
