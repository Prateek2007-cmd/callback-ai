"""Config for the Linphone + Pipecat SIP bot.

Secrets come from a local env file (default: linphone.env next to this
file) or from real environment variables. NOTHING here prints or logs
a secret value: usernames and domains are fine to log, passwords never
are. Copy config.example.env to linphone.env and fill it in — linphone.env
is git-ignored and must never be pasted into chat.
"""
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent

# Keys the bot reads. LUFFY_SIP_PASSWORD is the Linphone account password
# for Muse's own SIP username; PRATEEK_SIP_USER is only a username
# (used to build the dial URI and to gate inbound calls).
REQUIRED = ("LUFFY_SIP_USER", "LUFFY_SIP_PASSWORD", "PRATEEK_SIP_USER")

DEFAULTS = {
    "LUFFY_SIP_DOMAIN": "sip.linphone.org",
    "SIP_TRANSPORT": "tls",
    # Linphone's free proxy negotiates G.711 reliably, and Opus is
    # offered FIRST since 2026-11-30 (Prateek: clearer audio).
    # The Opus module IS in this baresip build — verified live on
    # Azure 2026-11-30: "opus/48000/2" constructs, native log shows
    # "aucodec: opus/48000/2", no codec error. The earlier
    # "audio codec not found: opus/8000/1" was the bare name
    # implying 8 kHz — Opus is only registered at 48 kHz, and only
    # stereo: "opus/48000/1" is NOT found. A bare "opus" must
    # never be listed. pcma/pcmu stay as fallback so a failed
    # Opus negotiation still falls back to working audio.
    "SIP_AUDIO_CODECS": "opus/48000/2,pcma,pcmu",
    # Brain — same as the live server. FREEPI_URL is the OpenAI-
    # compatible BASE URL ending in /v1: the OpenAI client appends
    # /chat/completions itself. Do NOT put /chat/completions here —
    # that doubles the path (POST .../chat/completions/chat/completions
    # -> 404, which killed the LLM mid-call on 2026-11-29).
    # On the Azure VM, point it at the tunnel
    # (http://127.0.0.1:18452/v1). Config.freepi_base_url() also strips
    # a trailing /chat/completions if one is present, so old env files
    # keep working.
    "FREEPI_URL": "http://127.0.0.1:8452/v1",
    "FREEPI_MODEL": "deepseek-v4.1-flash",
    # DeepAI gateway (second link in the LLM chain). On the Hatch VM
    # it runs on 10087; on Azure it is reached through the 18453
    # reverse tunnel — set DEEPAI_URL in linphone.env there.
    "DEEPAI_URL": "http://127.0.0.1:10087/v1",
    # Keys for the later LLM chain links (100milionseek, FreeInference,
    # Antseed). Empty = auto-discover: llm-keys.env next to the bot,
    # else ~/workspace/orchestrator/gateway-credentials (Hatch only).
    # Never print these values; never put them in chat or logs.
    "LLM_KEYS_FILE": "",
    # STT: faster-whisper model + compute type. "tiny" again since
    # 2026-11-30 ~01:00 IST: "small" was tried, heard "biryani or
    # dosa" correctly but dropped it on the confidence gate, and
    # 6-12s turns were too slow — speed wins, back to tiny.
    # Set WHISPER_MODEL back to "small" in linphone.env to retry.
    "WHISPER_MODEL": "tiny",
    "WHISPER_COMPUTE_TYPE": "int8",
    "TTS_BACKEND": "edge",  # edge | piper | hatch. Edge (Microsoft
    # Edge TTS, free, no key, en-US-AriaNeural) is the default
    # since 2026-11-30 02:12 IST (Prateek: "yup use aria then") —
    # female, US, the most human Edge voice. NeerjaExpressive was
    # picked 02:11 IST and superseded by Aria one minute later,
    # before it ever spoke on a call. Piper is the offline fallback
    # when Edge is unreachable (warm-up tries Edge, then Piper,
    # instead of going silent). Hatch is this VM's CLI.
    "EDGE_TTS_VOICE": "en-US-AriaNeural",
    "EDGE_TTS_RATE": "+5%",
    "EDGE_TTS_PROXY": "",
    "EDGE_TTS_CA_FILE": "",
    "TTS_BIN": "/opt/hatch/bin/tts",
    "PIPER_BIN": "piper",
    "PIPER_VOICE": "",
    "LINPHONE_GREETING": (
        "Hey, it's Luffy. You're on Linphone — this is a test "
        "call, and it's free. What's up?"
    ),
    # SIP trace (baresip debug + full SIP message log). Off by default;
    # set SIP_TRACE=1 (or pass --debug-sip) when diagnosing a call
    # failure — e.g. the outbound "Function not implemented [38]".
    "SIP_TRACE": "0",
}


def load_env_file(path: Path) -> dict:
    """Read KEY=VALUE lines. No quoting/expansion magic; '#' comments."""
    values = {}
    if not path.is_file():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


class Config:
    def __init__(self, env_path: Path | None = None):
        path = env_path or (BASE / "linphone.env")
        file_vals = load_env_file(path)
        merged = dict(DEFAULTS)
        merged.update(file_vals)
        # Real environment variables win over the file.
        for key in list(merged) + list(REQUIRED):
            if key in os.environ and os.environ[key] != "":
                merged[key] = os.environ[key]
        self.values = merged
        self.env_path = path

    def get(self, key: str, default: str = "") -> str:
        return self.values.get(key, default)

    def freepi_base_url(self) -> str:
        """OpenAI-compatible base URL for the LLM (ends in /v1).

        The OpenAI client appends /chat/completions itself, so any
        trailing /chat/completions (or /) in the configured value is
        stripped. This is the fix for the 2026-11-29 bug where the
        request went to .../chat/completions/chat/completions -> 404
        and the LLM service died mid-call."""
        url = self.get("FREEPI_URL", "").rstrip("/")
        while url.endswith("/chat/completions"):
            url = url[: -len("/chat/completions")].rstrip("/")
        return url

    def missing(self) -> list:
        return [k for k in REQUIRED if not self.values.get(k)]

    @property
    def luffy_sip_uri(self) -> str:
        return f"sip:{self.get('LUFFY_SIP_USER')}@{self.get('LUFFY_SIP_DOMAIN')}"

    def prateek_sip_uri(self) -> str:
        return f"sip:{self.get('PRATEEK_SIP_USER')}@{self.get('LUFFY_SIP_DOMAIN')}"

    def audio_codecs(self) -> tuple:
        return tuple(c.strip() for c in
                     self.get("SIP_AUDIO_CODECS").split(",") if c.strip())
