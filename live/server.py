#!/usr/bin/env python3
"""Luffy Call LIVE voice server — this VM (Hatch agent VM).

Pipeline: mic PCM 16 kHz mono in -> Silero VAD -> faster-whisper tiny
(segment STT) -> DeepSeek v4.1 Flash streaming via FreePi :8452 ->
sentence-chunked Muse TTS CLI --stream -> ffmpeg -> PCM 16 kHz mono out.

Why not Pipecat's transport / Parakeet (honest notes, see VERIFY.md):
- pipecat-ai IS installed (1.17.0) but its FastAPI WebSocket transport
  speaks Pipecat's own frame protocol. The Android client needs the
  simple custom protocol in PROTOCOL.md, so the transport here is a
  plain FastAPI WebSocket with an explicit asyncio pipeline. Same
  building blocks (Silero VAD, streaming LLM, TTS CLI), no framework
  magic in the hot path.
- Parakeet TDT 0.6B INT8 streaming measured RTF 1.8-6.8 on this cell
  (1.5 shared vCPU) — unusable live. faster-whisper tiny INT8 measures
  RTF 0.14-0.18 with near-perfect transcripts (+initial_prompt fixes
  the "Luffy"/"Hyderabad" proper nouns), so it is the live STT.

Wire protocol: see PROTOCOL.md. WebSocket lives at path "/" — Caddy
on Azure strips the /luffy-call/live prefix, so the public URL
wss://prateek-antseed.duckdns.org/luffy-call/live maps to "/" here.
"/live" is also accepted for direct local testing.

Auth: Bearer token, same as the slow API (~/workspace/luffy-call/secret).
Send it as an Authorization header, or as the first message
{"type":"auth","token":"..."}. It is NEVER printed or logged.

One call at a time. Audio frames are transient: processed, discarded,
never recorded. Only the text transcript + 3-line summary are kept,
in a local file under live/calls/ (NOT the slow message queue — the
watch cron would treat a transcript message as a task and ring him).
Long tasks are handed off to the slow store as real messages instead.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import wave
from pathlib import Path

import numpy as np

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import context as ctx  # noqa: E402

import uvicorn  # noqa: E402
from fastapi import FastAPI, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("live")

HOST = "127.0.0.1"
PORT = int(os.environ.get("LUFFY_LIVE_PORT", "8092"))
FREEPI_URL = os.environ.get("FREEPI_URL", "http://127.0.0.1:8452/v1/chat/completions")
FREEPI_MODEL = "deepseek-v4.1-flash"
SLOW_API = os.environ.get(
    "LUFFY_SLOW_API",
    "https://prateek-antseed.duckdns.org/luffy-call/api/message")
TTS_BIN = "/opt/hatch/bin/tts"
SAMPLE_RATE = 16000
FRAME_SAMPLES = 320          # 20 ms frames in, 100 ms chunks out
VAD_WINDOW = 512             # Silero window at 16 kHz = 32 ms
MIN_SPEECH_MS = 250          # min continuous speech to count as speech
BARGE_MIN_SPEECH_MS = 350    # higher bar while Luffy is speaking
ENDPOINT_SILENCE_MS = 500    # trailing silence that ends a turn
TTS_IGNORE_MS = 100          # ignore VAD just after TTS starts
MAX_SEGMENT_S = 30           # hard cap on one spoken segment

# ---- token (never printed, never logged) -------------------------------
def _load_token() -> str:
    t = os.environ.get("LUFFY_CALL_TOKEN", "").strip()
    if t:
        return t
    p = Path.home() / "workspace" / "luffy-call" / "secret"
    return p.read_text().strip()

TOKEN = _load_token()
TOKEN_FP = hashlib.sha256(TOKEN.encode()).hexdigest()[:12]

# ---- Twilio PSTN bridge (Phase 2, 2026-11-29) --------------------------
# Twilio Media Streams: mulaw 8 kHz <-> PCM 16 kHz mono. Auth is NOT a
# Bearer token (Twilio cannot send one): the WS handler only accepts a
# `start` event whose callSid is in twilio_allowlist.json, written by
# twilio_out.py when it places a call (10-min expiry, 0600). No other
# CallSid gets audio. The PSTN call reuses the same CallSession
# pipeline (VAD / faster-whisper tiny / LLM / TTS / barge-in) and the
# same `active_call` slot, so an app call and a PSTN call never overlap.
# STT is confidence-gated only — NO hotwords / word-fix / fuzzy tricks
# (v2.2.1, Prateek's explicit instruction).
TWILIO_ALLOWLIST_FILE = BASE / "twilio_allowlist.json"
TWILIO_GREETING = ("Hey, it's Luffy. You're on a live call — "
                   "you've got ten minutes on this trial, then it cuts "
                   "off. What's up?")

try:
    import audioop as _audioop
except ImportError:  # Python 3.13+ removed audioop; numpy fallback below
    _audioop = None


def _mulaw_to_pcm16k(data: bytes, state=None):
    """Twilio media payload (mulaw 8 kHz) -> PCM 16 kHz mono bytes."""
    if _audioop is not None:
        pcm8 = _audioop.ulaw2lin(data, 2)
        pcm16, state = _audioop.ratecv(pcm8, 2, 1, 8000, 16000, state)
        return pcm16, state
    # numpy fallback: G.711 u-law decode (ITU G.711 expansion table),
    # then linear resample 8 kHz -> 16 kHz by sample duplication.
    import numpy as _np
    tbl = []
    for b in range(256):
        b ^= 0xFF
        sign = -1 if (b & 0x80) else 1
        exp = (b >> 4) & 0x07
        mant = b & 0x0F
        val = ((mant << 3) + 0x84) << exp
        tbl.append(sign * (val - 0x84))
    table = _np.array(tbl, dtype=_np.int16)
    pcm8 = table[_np.frombuffer(data, dtype=_np.uint8)].astype(_np.float32)
    idx = _np.arange(len(pcm8) * 2) // 2
    pcm16 = pcm8[idx].astype(_np.int16)
    return pcm16.tobytes(), state


def _pcm16k_to_mulaw8k(data: bytes, state=None):
    """PCM 16 kHz mono bytes -> mulaw 8 kHz bytes (Twilio media)."""
    if _audioop is not None:
        pcm8, state = _audioop.ratecv(data, 2, 1, 16000, 8000, state)
        return _audioop.lin2ulaw(pcm8, 2), state
    import numpy as _np
    s = _np.frombuffer(data, dtype=_np.int16).astype(_np.float32)
    s8 = s[::2]  # 16 kHz -> 8 kHz by decimation (no anti-alias filter;
    # TTS audio is band-limited speech; acceptable for the trial)
    # G.711 u-law encode.
    out = bytearray()
    for v in s8.astype(_np.int16):
        sign = 0x80 if v < 0 else 0
        v = abs(int(v))
        v = min(v, 32635)
        exp = 7
        for e in range(7, -1, -1):
            if v >= (0x84 << e):
                exp = e
                break
        mant = (v >> (exp + 3)) & 0x0F if exp >= 0 else (v >> 3) & 0x0F
        out.append((~(sign | (exp << 4) | mant)) & 0xFF)
    return bytes(out), state


def _twilio_allowlist() -> list:
    try:
        entries = json.loads(TWILIO_ALLOWLIST_FILE.read_text())
        if not isinstance(entries, list):
            return []
        now = time.time()
        return [e for e in entries if e.get("expires_epoch", 0) > now]
    except Exception:
        return []


def _twilio_call_allowed(call_sid: str) -> bool:
    if not call_sid:
        return False
    return any(e.get("call_sid") == call_sid
               for e in _twilio_allowlist())

# ---- Plivo PSTN bridge (2026-11-29) -------------------------------------
# Twilio trial blocks <Stream>, so the live bridge moved to Plivo.
# Plivo audio streaming: Answer URL returns <Stream bidirectional
# "true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">
# wss://.../luffy-call/plivo</Stream>. Plivo opens the WS and sends
# JSON events: start (callId, streamId) / media (base64 mulaw 8 kHz)
# / dtmf / stop. Outbound audio is `playAudio` events with a base64
# mulaw payload (media: {contentType, sampleRate, payload}).
# Auth is the same shape as Twilio: the WS handler only accepts a
# `start` whose callId is in plivo_allowlist.json, written by
# plivo_out.py when it places a call (10-min expiry, 0600) — the
# request_uuid from POST /Call/ is the callId. Reuses the same
# CallSession pipeline and the same `active_call` slot.
# STT is confidence-gated only — NO hotwords / word-fix / fuzzy
# tricks (Prateek's explicit instruction).
PLIVO_ALLOWLIST_FILE = BASE / "plivo_allowlist.json"
PLIVO_GREETING = ("Hey, it's Luffy. You're on a live call "
                  "from my Plivo number. What's up?")


def _plivo_allowlist() -> list:
    try:
        entries = json.loads(PLIVO_ALLOWLIST_FILE.read_text())
        if not isinstance(entries, list):
            return []
        now = time.time()
        return [e for e in entries if e.get("expires_epoch", 0) > now]
    except Exception:
        return []


def _plivo_call_allowed(call_uuid: str) -> bool:
    if not call_uuid:
        return False
    return any(e.get("call_uuid") == call_uuid
               for e in _plivo_allowlist())


# Inbound calls (Prateek dials the Plivo number himself) have no
# allowlist entry — the callId is only known when Plivo connects.
# Accept them only when the caller is Prateek's verified mobile
# (last 10 digits, as carried in the Plivo `start` event's `from`).
_PRATEEK_MOBILE_LAST10 = "XXXXXXXXXX"


def _plivo_inbound_allowed(start: dict, data: dict) -> bool:
    caller = (start.get("from") or start.get("caller")
              or data.get("from") or "")
    digits = "".join(ch for ch in str(caller) if ch.isdigit())
    return bool(digits) and digits.endswith(_PRATEEK_MOBILE_LAST10)

# ---- models (loaded once at startup) -----------------------------------
vad = None
stt = None
import sherpa_onnx  # noqa: E402

def load_models():
    global vad, stt
    t0 = time.time()
    vad = sherpa_onnx.VoiceActivityDetector(
        sherpa_onnx.VadModelConfig(
            silero_vad=sherpa_onnx.SileroVadModelConfig(
                model=str(BASE / "models" / "silero-vad" / "silero_vad.onnx"),
                threshold=0.5, min_silence_duration=0.25,
                min_speech_duration=0.25, window_size=VAD_WINDOW),
            sample_rate=SAMPLE_RATE, num_threads=1),
        buffer_size_in_seconds=60)
    log.info("VAD ready in %.1fs", time.time() - t0)
    t0 = time.time()
    from faster_whisper import WhisperModel
    stt = WhisperModel(STT_MODEL, device="cpu", compute_type="int8",
                       cpu_threads=2, num_workers=1)
    log.info("STT (faster-whisper %s int8) ready in %.1fs",
             STT_MODEL, time.time() - t0)

# STT config (v2.2.1, 2026-11-28 — Prateek: no hardcoded tricks):
# The v2.2 hotwords / initial-prompt priming / correction map are
# REMOVED. They made tiny hallucinate whole sentences from hums
# ("hmm hmm" -> "Ring me in 2 minutes.") — the prompt literally
# contained that sentence. Plain transcribe only; junk audio is
# rejected by confidence, not rewritten by word lists. If tiny
# mishears a real word, that is an honest miss — better than an
# invented sentence.
STT_MODEL = "tiny"
STT_BEAM_SIZE = 5
# Confidence gate for segments (faster-whisper Segment fields):
# no_speech_prob > 0.6 means the model itself thinks this is not
# speech; avg_logprob < -1.0 means it is guessing. Drop those.
STT_MAX_NO_SPEECH_PROB = 0.6
STT_MIN_AVG_LOGPROB = -1.0

def transcribe_segment(samples: np.ndarray) -> str:
    """Segment STT on one VAD-delimited utterance. Runs in a thread.
    Plain transcribe, no prompt/hotwords/word lists. Returns '' when
    every segment fails the confidence gate (hums, noise, silence)."""
    segs, _ = stt.transcribe(
        samples, beam_size=STT_BEAM_SIZE, language="en", vad_filter=False)
    kept = []
    for s in segs:
        if s.no_speech_prob > STT_MAX_NO_SPEECH_PROB:
            log.info("STT dropped non-speech segment "
                     "(no_speech_prob=%.2f): %r",
                     s.no_speech_prob, s.text.strip())
            continue
        if s.avg_logprob < STT_MIN_AVG_LOGPROB:
            log.info("STT dropped low-confidence segment "
                     "(avg_logprob=%.2f): %r",
                     s.avg_logprob, s.text.strip())
            continue
        kept.append(s.text)
    return "".join(kept).strip()

# ---- LLM (streaming, FreePi only) --------------------------------------
import aiohttp  # noqa: E402

SENT_END = re.compile(r"(.*?[.!?])(?:\s+|$)")

async def llm_stream(messages, abort: asyncio.Event, max_tokens: int = 200):
    """Yield (text_chunk, ttft_seconds_or_None). Raises on HTTP error.

    NOTE: FreePi's v4.1 route streams reasoning_content deltas BEFORE
    content (same disease as DeepAI, smaller). max_tokens must leave
    room for the reasoning, or the reply comes back empty — the summary
    call with max_tokens=120 returned zero content tokens. We only read
    delta.content and ignore reasoning deltas.
    """
    import json as _json
    t0 = time.time()
    ttft = None
    # trust_env=True: aiohttp does NOT read proxy env vars by default,
    # and without the egress proxy this VM cannot reach the internet.
    async with aiohttp.ClientSession(trust_env=True) as s:
        async with s.post(FREEPI_URL, json={
                "model": FREEPI_MODEL, "stream": True,
                "max_tokens": max_tokens, "temperature": 0.7,
                "messages": messages},
                timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status != 200:
                raise RuntimeError(f"LLM HTTP {r.status}")
            async for raw in r.content:
                if abort.is_set():
                    return
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    d = _json.loads(data)
                except _json.JSONDecodeError:
                    continue
                choices = d.get("choices") or []
                if not choices:
                    continue
                tok = (choices[0].get("delta") or {}).get("content") or ""
                if tok:
                    if ttft is None:
                        ttft = time.time() - t0
                    yield tok, ttft

# ---- TTS (sentence-chunked, CLI --stream -> ffmpeg -> PCM) --------------
class TTSSpeaker:
    """One sentence of TTS. Streams PCM 16 kHz mono chunks via callback."""

    def __init__(self):
        self.proc = None
        self.ff = None
        self.killed = False

    async def speak(self, text: str, on_pcm, abort: asyncio.Event):
        """on_pcm(bytes) called per PCM chunk. Returns spoken seconds."""
        self.proc = await asyncio.create_subprocess_exec(
            TTS_BIN, "speak", "--stream", "--text-stdin", "--format", "mp3",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        self.ff = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le",
            "-ar", "16000", "-ac", "1", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        # pump tts stdout -> ffmpeg stdin in background
        pump = asyncio.create_task(self._pump())
        self.proc.stdin.write(text.encode())
        await self.proc.stdin.drain()
        self.proc.stdin.close()
        spoken = 0.0
        first = None
        t0 = time.time()
        # Pace PCM to real time: the client plays chunks back-to-back, so
        # the server must not stream a 3 s sentence in 0.3 s of wall time.
        # Without pacing, "speaking" ends long before the phone finishes
        # playing, and barge-in would miss interruptions in the tail.
        next_send = time.time()
        try:
            while True:
                if abort.is_set():
                    break
                chunk = await asyncio.wait_for(self.ff.stdout.read(3200),
                                               timeout=15)
                if not chunk:
                    break
                if first is None:
                    first = time.time() - t0
                chunk_s = len(chunk) / 32000.0
                spoken += chunk_s
                await on_pcm(chunk)
                next_send += chunk_s
                delay = next_send - time.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                else:
                    next_send = time.time()  # we fell behind; don't pile up sleep
        except asyncio.TimeoutError:
            log.warning("TTS ffmpeg read timed out")
        finally:
            self.kill()
            pump.cancel()
            try:
                await asyncio.wait_for(pump, timeout=2)
            except Exception:
                pass
            # reap the killed children so asyncio does not warn about
            # an exit status already read
            for p in (self.proc, self.ff):
                if p is not None:
                    try:
                        await asyncio.wait_for(p.wait(), timeout=2)
                    except Exception:
                        pass
        return spoken, first

    async def _pump(self):
        try:
            while True:
                b = await self.proc.stdout.read(8192)
                if not b:
                    break
                self.ff.stdin.write(b)
                await self.ff.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                self.ff.stdin.close()
            except Exception:
                pass

    def kill(self):
        self.killed = True
        for p in (self.ff, self.proc):
            if p is not None:
                try:
                    p.kill()
                except Exception:
                    pass

# ---- slow-store write-back (handoff + call-end summary) ----------------
async def slow_post(text: str) -> dict | None:
    """POST one message to the slow store. Returns parsed JSON or None."""
    try:
        # trust_env=True is REQUIRED: aiohttp ignores proxy env vars by
        # default, and without the egress proxy this VM cannot reach the
        # public API at all (SSL WRONG_VERSION_NUMBER). This was broken
        # for every handoff + call-end write-back until v2.2.
        async with aiohttp.ClientSession(trust_env=True) as s:
            async with s.post(SLOW_API, json={"text": text},
                              headers={"Authorization": f"Bearer {TOKEN}"},
                              timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status in (200, 201):
                    return await r.json()
                log.warning("slow API POST %s -> %s", SLOW_API, r.status)
    except Exception as e:
        log.warning("slow API POST failed: %s", e)
    return None

async def summarize(text: str) -> str:
    """3-line summary of a transcript via FreePi (best effort)."""
    try:
        msgs = [{"role": "system", "content":
                 "Summarise this phone call in 3 short lines: what was "
                 "asked, what was decided, what is still open. Plain words."},
                {"role": "user", "content": text[:4000]}]
        out = []
        abort = asyncio.Event()
        async for tok, _ in llm_stream(msgs, abort, max_tokens=400):
            out.append(tok)
            if len("".join(out)) > 600:
                break
        abort.set()
        return "".join(out).strip()
    except Exception as e:
        log.warning("summary failed: %s", e)
        return ""

# ---- timed callbacks: "ring me / call me in N minutes" (v2.2) --------
# The live server itself only schedules; the firing is done by
# check_callbacks.py, run every minute from server-watchdog.sh.
# Jobs live in a JSON file (not memory) so they survive restarts and
# survive the call ending. One pending job at a time: a new request
# REPLACES the old one, so saying it twice never double-rings.
CALLBACKS_FILE = BASE / "callbacks.json"

NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "a": 1, "an": 1, "couple": 2,
}
_NUM_ALT = ("\\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
            "eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
            "seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|"
            "sixty|a|an|couple")

def _norm_words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9 ]", " ", text.lower()).split()

def parse_callback(text: str) -> int | None:
    """Detect 'ring/call me in N minutes/seconds' — STRICT, no fuzzy
    tricks. Only a literal 'call' or 'ring' word plus a duration
    counts. No bare default: 'call me' with no time returns None and
    Luffy asks 'in how long?' instead of guessing. 'ring me when it
    is done' is NOT a callback — that is the long-task handoff."""
    words = _norm_words(text)
    if not words:
        return None
    joined = " ".join(words)
    if "call" not in words and "ring" not in words:
        return None
    dur = None
    m = re.search(rf"({_NUM_ALT})\s+(second|sec|minute|min)s?\b", joined)
    if m:
        n = m.group(1)
        n = int(n) if n.isdigit() else NUMBER_WORDS.get(n, 1)
        dur = n * 60 if m.group(2).startswith("min") else n
    elif re.search(r"\bin a minute\b", joined):
        dur = 60
    if dur is None:
        return None
    # "I was on a call for 2 minutes" is a report, not a request.
    if (re.search(rf"\bfor\s+({_NUM_ALT})\s+(second|sec|minute|min)",
                   joined)
            and not re.search(r"\b(in|after)\b", joined)):
        return None
    return max(10, min(dur, 120 * 60))

def _load_callbacks() -> list:
    try:
        data = json.loads(CALLBACKS_FILE.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []

def _save_callbacks(jobs: list):
    tmp = CALLBACKS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(jobs, indent=2))
    tmp.replace(CALLBACKS_FILE)

def schedule_callback(seconds: int, raw_text: str) -> dict:
    jobs = [j for j in _load_callbacks() if j.get("status") != "pending"]
    now = time.time()
    job = {"id": f"cb{int(now)}", "created_at": now,
           "due_epoch": now + seconds, "seconds": seconds,
           "raw_text": raw_text, "status": "pending", "attempts": 0}
    jobs.append(job)
    _save_callbacks(jobs)
    log.info("callback scheduled: ring in %ds (job %s)", seconds, job["id"])
    return job

# ---- fast in-call tools (v2.2, workstream C: mini-Muse) --------------
# Quick lookups only — memory grep, file read, web search. Anything
# long hands off to the slow flow instead (see handle_turn).
MEMORY_MD = Path.home() / "MEMORY.md"
MEMORY_DIR = Path.home() / "memory"
WORKSPACE_DIR = Path.home() / "workspace"
TOOL_STOPWORDS = set(
    "what how when where which that this with from about have been "
    "your tell please just like does doing done going gonna".split())
SECRET_NAME_RES = [re.compile(p, re.I) for p in
                   ("secret", r"\.env", "keystore", "credentials",
                    r"\.pem$", r"\.key$")]

def _memory_grep(question: str) -> str:
    words = _norm_words(question)
    keys = [w for w in words if len(w) >= 4 and w not in TOOL_STOPWORDS]
    for w in ("eclipse", "tbpp", "acm", "dusk", "solstice", "twin",
              "aegis", "jarvis"):
        if w in words and w not in keys:
            keys.append(w)
    if not keys:
        return ""
    hits = []
    files = [MEMORY_MD] + sorted(MEMORY_DIR.glob("*.md")) \
        + sorted(MEMORY_DIR.glob("*/*.md"))
    for f in files:
        try:
            lines = f.read_text(errors="ignore").splitlines()
        except Exception:
            continue
        for line in lines:
            low = line.lower()
            if any(s in low for s in
                   ("secret", "token", "password", "api_key", "apikey")):
                continue
            score = sum(1 for k in keys if k in low)
            if score:
                hits.append((score, line.strip()[:220]))
    hits.sort(key=lambda h: -h[0])
    seen, out = set(), []
    for _, line in hits[:4]:
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    return "\n".join(out)

def _read_workspace_file(text: str) -> str | None:
    m = re.search(
        r"(?:read|open|show|check|what(?:'s| is) in|look (?:at|in))"
        r"(?: my)? (?:the )?file ([A-Za-z0-9_./\- ]+?)(?:\?|$)",
        text, re.I)
    if not m:
        return None
    name = m.group(1).strip().strip("\"'")
    if any(p.search(name) for p in SECRET_NAME_RES):
        return None
    p = (WORKSPACE_DIR / name).resolve()
    if not (str(p).startswith(str(WORKSPACE_DIR))
            or str(p).startswith(str(MEMORY_DIR))):
        return None
    if not p.is_file() or p.stat().st_size > 50000:
        return None
    try:
        return p.read_text(errors="ignore")[:1200]
    except Exception:
        return None

def _web_search(query: str) -> str | None:
    try:
        import requests
        r = requests.get("https://lite.duckduckgo.com/lite/",
                         params={"q": query}, timeout=4,
                         headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        # Two passes: titles and snippets are separate <td>s, and a lazy
        # `.*?` + optional snippet group matches empty every time.
        import html as _html
        titles = [(_html.unescape(re.sub(r"<[^>]+>", "", m.group(1)).strip()),
                   m.start())
                  for m in re.finditer(
                      r"class=['\"]result-link['\"][^>]*>(.*?)</a>", r.text,
                      re.S)]
        snips = [(_html.unescape(re.sub(r"<[^>]+>", "", m.group(1)).strip()),
                  m.start())
                 for m in re.finditer(
                     r"class=['\"]result-snippet['\"][^>]*>(.*?)</td>",
                     r.text, re.S)]
        out = []
        for title, tpos in titles[:3]:
            snip = ""
            for s, spos in snips:
                if spos > tpos:
                    snip = s
                    break
            if title:
                out.append(f"{title} — {snip}"[:240].rstrip(" —"))
        return "\n".join(out) if out else None
    except Exception as e:
        log.info("web search failed: %s", e)
        return None

WEB_TRIGGERS = ("price", "news", "weather", "latest", "score", "won",
                "search", "look up", "google", "current", "today",
                "happening", "who is")

def fast_tools(text: str) -> str:
    """Best-effort quick facts for the LLM. Short string or ''.
    Runs in a thread; never raises."""
    try:
        parts = []
        low = text.lower()
        qlike = ("?" in text
                 or low.startswith(("how", "what", "when", "where", "who",
                                    "why", "is ", "are ", "did ", "do "))
                 or any(p in low for p in
                        ("eclipse", "tbpp", "dusk", "solstice", "twin",
                         "acm", "internship", "status", "going")))
        if qlike:
            mem = _memory_grep(text)
            if mem:
                parts.append("From Prateek's notes:\n" + mem)
        f = _read_workspace_file(text)
        if f:
            parts.append("From the file:\n" + f)
        if any(t in low for t in WEB_TRIGGERS):
            w = _web_search(text)
            if w:
                parts.append("From the web:\n" + w)
        return "\n\n".join(parts)[:2000]
    except Exception as e:
        log.info("fast_tools failed: %s", e)
        return ""

# ---- one call ------------------------------------------------------------
class CallSession:
    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.state = "idle"          # idle|listening|thinking|speaking
        self.muted = False
        self.turns: list[dict] = []  # {"role","content"} verbatim, last ~6 kept + summary
        self.summary = ""
        self.audio_q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self.abort_llm = asyncio.Event()
        self.abort_tts = asyncio.Event()
        self.speaker: TTSSpeaker | None = None
        self.tts_started_at = 0.0
        self.last_spoken_sentence = ""   # last fully-spoken assistant sentence
        self.current_reply = ""          # assistant reply being spoken (may be cut)
        self.barged = False              # set by barge_in; handle_turn saves the turn once
        self.turn_gen = 0                # increments per turn; barge-in invalidates the old turn
        self.active_gen = 0              # generation of the turn currently speaking
        self.timings: dict = {}
        self.ended = False
        self.turn_count = 0

    async def send(self, obj: dict):
        await self.ws.send_text(json.dumps(obj))

    async def send_audio_pcm(self, chunk: bytes):
        """Deliver one PCM 16 kHz mono chunk to the caller. App calls:
        raw binary frames. Twilio calls override this to resample +
        mulaw-encode into Media Stream `media` messages."""
        await self.ws.send_bytes(chunk)

    async def set_state(self, state: str):
        self.state = state
        await self.send({"type": "state", "state": state})

    # -- audio processing loop (VAD + endpointing + barge-in) -------------
    async def audio_loop(self):
        last_iter = time.time()
        buf = np.zeros(0, dtype=np.float32)   # pending samples for VAD windows
        seg = []                              # samples of current utterance
        speech_ms = 0                         # continuous speech
        silence_ms = 0                        # continuous silence
        in_speech = False
        pre_roll = np.zeros(0, dtype=np.float32)
        while not self.ended:
            now = time.time()
            if now - last_iter > 0.3:
                log.info("AUDIO LOOP LAG: %.2fs gap, qsize=%d state=%s",
                         now - last_iter, self.audio_q.qsize(), self.state)
            last_iter = now
            try:
                pcm = await asyncio.wait_for(self.audio_q.get(), timeout=0.1)
            except asyncio.TimeoutError:
                pcm = None
            if pcm is None:
                # idle tick: let trailing silence age out
                silence_ms += 100
                if in_speech and silence_ms >= ENDPOINT_SILENCE_MS:
                    asyncio.create_task(self._endpoint(seg))
                    seg, in_speech, speech_ms, silence_ms = [], False, 0, 0
                continue
            if self.muted:
                continue
            samples = (np.frombuffer(pcm, dtype=np.int16)
                       .astype(np.float32) / 32768.0)
            # keep ~500 ms pre-roll so word onsets are not clipped
            # (VAD needs ~250 ms of speech before it declares speech)
            pre_roll = np.concatenate([pre_roll, samples])[-8000:]
            buf = np.concatenate([buf, samples])
            while len(buf) >= VAD_WINDOW:
                win = buf[:VAD_WINDOW]
                buf = buf[VAD_WINDOW:]
                vad.accept_waveform(win)
                speaking = vad.is_speech_detected()
                if os.environ.get("LIVE_DEBUG_VAD") and speaking:
                    log.info("VAD speech win: state=%s speech_ms=%d in_speech=%s",
                             self.state, speech_ms, in_speech)
                # ignore VAD just after TTS starts (echo guard)
                if (self.state == "speaking" and self.tts_started_at and
                        time.time() - self.tts_started_at < TTS_IGNORE_MS / 1000):
                    speaking = False
                if speaking:
                    speech_ms += 32
                    silence_ms = 0
                    if not in_speech:
                        need = (BARGE_MIN_SPEECH_MS if self.state == "speaking"
                                else MIN_SPEECH_MS)
                        if speech_ms >= need:
                            if self.state == "speaking":
                                await self.barge_in()
                            in_speech = True
                            seg = [pre_roll.copy()]
                    else:
                        seg.append(win.copy())
                else:
                    silence_ms += 32
                    speech_ms = 0
                    if in_speech:
                        seg.append(win.copy())
                        if (silence_ms >= ENDPOINT_SILENCE_MS or
                                sum(len(s) for s in seg) / 16000 > MAX_SEGMENT_S):
                            # Run the endpoint (STT + whole turn) as a
                            # background task: awaiting it here would stall
                            # the VAD loop for the entire turn, queue up mic
                            # frames, and make barge-in impossible.
                            asyncio.create_task(self._endpoint(seg))
                            seg, in_speech, silence_ms = [], False, 0

    async def _endpoint(self, seg):
        if not seg:
            return
        samples = np.concatenate(seg)
        if len(samples) < 8000:  # <0.5 s of audio: ignore (noise/click)
            return
        t0 = time.time()
        text = await asyncio.to_thread(transcribe_segment, samples)
        stt_s = time.time() - t0
        if not text:
            return
        log.info("STT (%.2fs, %.2fs audio): %s", stt_s, len(samples) / 16000, text)
        await self.send({"type": "transcript", "role": "user",
                         "text": text, "final": True})
        self.turns.append({"role": "user", "content": text})
        self.timings["stt_s"] = round(stt_s, 2)
        self.turn_gen += 1
        await self.handle_turn(text, self.turn_gen)

    # -- one user turn ------------------------------------------------------
    async def handle_turn(self, text: str, gen: int):
        self.active_gen = gen
        self.turn_count += 1
        # Timed callback FIRST: "ring me in 2 minutes" must never fall
        # through to the generic handoff (which has no timer at all).
        cb_seconds = parse_callback(text)
        if cb_seconds is not None:
            job = schedule_callback(cb_seconds, text)
            await self.send({"type": "callback", "seconds": cb_seconds,
                             "job_id": job["id"]})
            if cb_seconds < 60:
                confirm = f"Okay, I'll ring you in {cb_seconds} seconds."
            elif cb_seconds % 60 == 0:
                m = cb_seconds // 60
                confirm = (f"Okay, I'll ring you in {m} "
                           f"minute{'s' if m != 1 else ''}.")
            else:
                confirm = (f"Okay, I'll ring you in {cb_seconds // 60} "
                           f"minutes and {cb_seconds % 60} seconds.")
            await self.set_state("speaking")
            await self.speak_reply(confirm, gen)
            return
        if ctx.is_long_task(text):
            await self.set_state("speaking")
            reply = ctx.HANDOFF_REPLY
            res = await slow_post(
                f"[live-call handoff] Prateek asked in a live call: {text}")
            if res:
                await self.send({"type": "handoff", "text": text,
                                 "message_id": res.get("id")})
            else:
                await self.send({"type": "handoff", "text": text,
                                 "message_id": None,
                                 "error": "slow store unreachable"})
            await self.speak_reply(reply, gen)
            return
        await self.set_state("thinking")
        t_turn0 = time.time()
        # Fast in-call tools (mini-Muse): memory / file / web, only when
        # the turn looks like a question. Cheap grep adds ~0.1 s; web
        # search only fires on external-looking questions.
        tool_note = await asyncio.to_thread(fast_tools, text)
        messages = ctx.build_messages(self.summary, self.turns)
        if tool_note:
            messages.append({"role": "system",
                             "content": "Quick facts for this reply (use "
                             "them, keep it short):\n" + tool_note})
            log.info("fast tools: %d chars for %r", len(tool_note),
                     text[:40])
        self.abort_llm.clear()
        self.abort_tts.clear()
        self.barged = False
        self.current_reply = ""
        self.last_spoken_sentence = ""
        await self.set_state("speaking")
        buf = ""
        ttft = None
        first_audio_at = None
        try:
            async for tok, tt in llm_stream(messages, self.abort_llm):
                if gen != self.active_gen:
                    break  # a newer turn (or barge-in) superseded this one
                if ttft is None:
                    ttft = tt
                self.current_reply += tok
                buf += tok
                # sentence boundary? speak it now, keep the tail buffered
                m = SENT_END.match(buf)
                while m:
                    sent = m.group(1).strip()
                    rest = buf[m.end():]
                    if sent:
                        spoken, first = await self._speak_sentence(sent, gen)
                        if first is not None and first_audio_at is None:
                            first_audio_at = first
                    buf = rest
                    m = SENT_END.match(buf)
                    if self.abort_llm.is_set() or self.barged or gen != self.active_gen:
                        break
                if self.abort_llm.is_set():
                    break
        except Exception as e:
            log.warning("LLM stream failed: %s", e)
            await self.send({"type": "error", "error": f"LLM failed: {e}"})
            buf = "Sorry, I lost the thread there. Say that again?"
        if buf.strip() and not self.abort_llm.is_set() and not self.barged \
                and gen == self.active_gen:
            await self._speak_sentence(buf.strip(), gen)
        # save the reply as actually heard: truncate at last spoken sentence
        heard = self.last_spoken_sentence
        if heard:
            self.turns.append({"role": "assistant", "content": heard})
        self.timings.update({
            "turn_s": round(time.time() - t_turn0, 2),
            "llm_ttft_s": round(ttft, 2) if ttft else None,
            "tts_first_audio_s": (round(first_audio_at, 2)
                                  if first_audio_at else None),
        })
        log.info("turn %d done in %.2fs (ttft=%s, tts_first=%s)",
                 self.turn_count, self.timings["turn_s"],
                 self.timings["llm_ttft_s"], self.timings["tts_first_audio_s"])
        if not self.ended and self.state == "speaking":
            await self.set_state("listening")
        # rolling summary: fold older turns every 6 turns, in background
        if self.turn_count % 6 == 0 and len(self.turns) > ctx.MAX_HISTORY_TURNS:
            asyncio.create_task(self._roll_summary())

    async def _roll_summary(self):
        old = self.turns[:-ctx.MAX_HISTORY_TURNS]
        if not old:
            return
        text = "\n".join(f"{t['role']}: {t['content']}" for t in old)
        s = await summarize(text)
        if s:
            self.summary = ((self.summary + "\n" + s).strip()
                            if self.summary else s)
            log.info("rolling summary updated (%d chars)", len(self.summary))

    async def _speak_sentence(self, sentence: str, gen: int):
        """Speak one sentence; returns (spoken_seconds, first_audio_s)."""
        if self.abort_tts.is_set() or gen != self.active_gen:
            return 0.0, None
        self.speaker = TTSSpeaker()
        self.tts_started_at = time.time()

        async def on_pcm(chunk: bytes):
            if not self.abort_tts.is_set():
                await self.send_audio_pcm(chunk)

        try:
            spoken, first = await self.speaker.speak(
                sentence, on_pcm, self.abort_tts)
        except Exception as e:
            log.warning("TTS failed for %r: %s", sentence[:40], e)
            return 0.0, None
        if not self.abort_tts.is_set() and not self.barged:
            self.last_spoken_sentence = sentence
        return spoken, first

    async def speak_reply(self, text: str, gen: int):
        """Speak a canned reply (handoff / greeting) as one TTS call."""
        self.abort_tts.clear()
        self.barged = False
        self.current_reply = text
        await self._speak_sentence(text, gen)
        # if barged mid-sentence, only what was fully spoken is saved
        saved = self.last_spoken_sentence if self.barged else text
        if saved:
            self.turns.append({"role": "assistant", "content": saved})
        if not self.ended:
            await self.set_state("listening")

    # -- barge-in -----------------------------------------------------------
    async def barge_in(self):
        t0 = time.time()
        log.info("BARGE-IN: user spoke over Luffy")
        self.barged = True
        self.turn_gen += 1        # invalidate the turn being spoken
        self.active_gen = self.turn_gen
        self.abort_llm.set()
        self.abort_tts.set()
        if self.speaker is not None:
            self.speaker.kill()
        await self.send({"type": "stop_audio"})
        await self.send({"type": "barge_in",
                         "truncated_at": self.last_spoken_sentence})
        # NOTE: abort flags stay set until the next handle_turn clears
        # them — clearing here would let the in-flight LLM loop resume
        # speaking. The interrupted turn is saved once by handle_turn.
        self.current_reply = ""
        self.timings["barge_in_stop_ms"] = round((time.time() - t0) * 1000)
        await self.set_state("listening")

    # -- call end -----------------------------------------------------------
    async def end_call(self, reason: str):
        if self.ended:
            return
        self.ended = True
        # Free the "one call at a time" slot FIRST: the summary + save
        # below take seconds, and a reconnect must not get "busy".
        global active_call
        if active_call is self:
            active_call = None
            last_timings.update(self.timings)
        self.abort_llm.set()
        self.abort_tts.set()
        if self.speaker is not None:
            self.speaker.kill()
        log.info("call ended (%s): %d turns", reason, self.turn_count)
        if self.turns:
            transcript = "\n".join(
                f"{t['role']}: {t['content']}" for t in self.turns)
            summary = await summarize(transcript)
            self._save_transcript(transcript, summary)
        try:
            await self.send({"type": "end", "reason": reason})
        except Exception:
            pass

    def _save_transcript(self, transcript: str, summary: str):
        """Call record goes to a LOCAL file, not the slow message queue.
        The watch cron treats every unanswered slow message as a task
        to answer + ring — posting transcripts there would ring him
        after every call. Handoffs still go through slow_post."""
        try:
            d = BASE / "calls"
            d.mkdir(exist_ok=True)
            fn = d / f"call-{time.strftime('%Y%m%d-%H%M%S')}.md"
            fn.write_text(
                f"# Live call {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                f"{transcript}\n\n---\nSummary: {summary or '(none)'}\n")
            log.info("call transcript saved to %s", fn)
        except Exception as e:
            log.warning("saving call transcript failed: %s", e)

# ---- FastAPI app ---------------------------------------------------------
app = FastAPI(title="Luffy Call LIVE")
active_call: CallSession | None = None
last_timings: dict = {}
server_started_at = time.time()

@app.get("/health")
async def health():
    return {"ok": True, "live": active_call is not None,
            "uptime_s": round(time.time() - server_started_at, 1),
            "token_fp": TOKEN_FP, "last_timings": last_timings}

@app.get("/stats")
async def stats():
    return {"last_timings": last_timings,
            "turns": active_call.turn_count if active_call else 0,
            "state": active_call.state if active_call else "none"}

@app.get("/")
async def index():
    return JSONResponse({"service": "luffy-call-live",
                         "ws": "/ (or /live)", "test_client": "/test",
                         "health": "/health"})

@app.get("/test")
async def test_client():
    return FileResponse(BASE / "test-client.html", media_type="text/html")

async def handle_ws(ws: WebSocket):
    global active_call
    await ws.accept()
    authed = False
    auth_hdr = ws.headers.get("authorization", "")
    if auth_hdr.startswith("Bearer "):
        authed = hmac.compare_digest(auth_hdr[7:].strip(), TOKEN)
    if active_call is not None:
        await ws.send_text(json.dumps(
            {"type": "error", "error": "busy: another call is active"}))
        await ws.close(code=1013)
        return
    session = CallSession(ws)
    active_call = session
    log.info("call connected from %s (header auth: %s)",
             ws.client.host if ws.client else "?", authed)
    audio_task = asyncio.create_task(session.audio_loop())
    try:
        await session.send({"type": "state", "state": "listening",
                            "needs_auth": not authed})
        while True:
            msg = await ws.receive()
            if "bytes" in msg and msg["bytes"] is not None:
                if not authed:
                    continue  # audio before auth is dropped
                try:
                    session.audio_q.put_nowait(msg["bytes"])
                except asyncio.QueueFull:
                    pass  # drop oldest pressure: drop this frame
                continue
            if "text" in msg and msg["text"] is not None:
                try:
                    data = json.loads(msg["text"])
                except json.JSONDecodeError:
                    continue
                mtype = data.get("type")
                if mtype == "auth":
                    if hmac.compare_digest(str(data.get("token", "")), TOKEN):
                        authed = True
                        await session.set_state("listening")
                        await session.send({"type": "state", "state": "listening",
                                            "authed": True})
                    else:
                        await ws.send_text(json.dumps(
                            {"type": "error", "error": "bad token"}))
                        await ws.close(code=4401)
                        return
                elif not authed:
                    continue
                elif mtype == "ping":
                    await session.send({"type": "pong"})
                elif mtype == "mute":
                    session.muted = bool(data.get("muted", True))
                    await session.send({"type": "mute",
                                        "muted": session.muted})
                elif mtype == "end":
                    await session.end_call("client ended")
                    break
                elif mtype == "text":
                    # typed fallback: treat as a finished user turn
                    text = str(data.get("text", "")).strip()
                    if text:
                        session.turns.append({"role": "user", "content": text})
                        await session.send({"type": "transcript", "role": "user",
                                            "text": text, "final": True})
                        session.turn_gen += 1
                        asyncio.create_task(
                            session.handle_turn(text, session.turn_gen))
    except WebSocketDisconnect:
        log.info("call websocket disconnected")
    except RuntimeError as e:
        # Starlette raises this if receive() is called after the
        # disconnect message was already consumed; same as a disconnect.
        log.info("call websocket disconnected (%s)", e)
    except Exception as e:
        log.warning("ws handler error: %s", e)
    finally:
        audio_task.cancel()
        # Slot is freed inside end_call (before its slow write-back).
        # This is only the safety net for paths where end_call never ran.
        if active_call is session:
            active_call = None
            last_timings.update(session.timings)
        try:
            await session.end_call("disconnect")
        except Exception:
            pass

@app.websocket("/")
async def ws_root(ws: WebSocket):
    await handle_ws(ws)

@app.websocket("/live")
async def ws_live(ws: WebSocket):
    await handle_ws(ws)


# ---- Twilio PSTN bridge (Phase 2) ---------------------------------------
class TwilioCallSession(CallSession):
    """CallSession over a Twilio Media Stream. Differences from the app:
    - No app UI: JSON control messages (state/transcript/...) are
      dropped, except stop_audio which becomes a Twilio `clear` event.
    - Outbound PCM is resampled 16 kHz -> 8 kHz, mulaw-encoded, and
      sent as 20 ms `media` messages on the stream.
    - Inbound mulaw is decoded by handle_twilio_ws and fed to audio_q.
    - PSTN has no app-side AEC: Luffy's own voice can echo back down
      the phone line and trip barge-in. The existing TTS_IGNORE_MS /
      BARGE_MIN_SPEECH_MS guards are the only defence; if it
      false-fires on the real test, tune those, do not add word lists.
    """

    def __init__(self, ws: WebSocket, stream_sid: str):
        super().__init__(ws)
        self.stream_sid = stream_sid
        self._out_state = None  # audioop ratecv state (16k -> 8k)

    async def send(self, obj: dict):
        if obj.get("type") == "stop_audio":
            try:
                await self.ws.send_text(json.dumps(
                    {"event": "clear", "streamSid": self.stream_sid}))
            except Exception:
                pass
        # every other app-UI message is dropped: Twilio only accepts
        # media / clear / mark events, and the phone has no UI to show
        # state or transcripts on.

    async def send_audio_pcm(self, chunk: bytes):
        mulaw, self._out_state = _pcm16k_to_mulaw8k(chunk, self._out_state)
        # Twilio media messages carry 20 ms each (160 mulaw bytes @8k).
        for i in range(0, len(mulaw), 160):
            payload = base64.b64encode(mulaw[i:i + 160]).decode()
            await self.ws.send_text(json.dumps(
                {"event": "media", "streamSid": self.stream_sid,
                 "media": {"payload": payload}}))


async def handle_twilio_ws(ws: WebSocket):
    """Twilio Media Streams handler. Auth = CallSid allowlist only.
    Twilio sends JSON text events: connected / start / media / dtmf /
    stop. No Bearer token is possible on this socket."""
    global active_call
    await ws.accept()
    stream_sid = None
    call_sid = None
    session = None
    audio_task = None
    in_state = None  # audioop ratecv state (8k -> 16k)
    try:
        while True:
            msg = await ws.receive()
            if "text" not in msg or msg["text"] is None:
                continue
            try:
                data = json.loads(msg["text"])
            except json.JSONDecodeError:
                continue
            event = data.get("event")
            if event == "connected":
                continue
            if event == "start":
                start = data.get("start", {}) or {}
                stream_sid = start.get("streamSid")
                call_sid = start.get("callSid")
                if not _twilio_call_allowed(call_sid):
                    log.warning("Twilio stream rejected: CallSid not in "
                                "allowlist (stream %s)",
                                (stream_sid or "?")[:12])
                    await ws.close(code=4401)
                    return
                if active_call is not None:
                    await ws.close(code=1013)
                    return
                session = TwilioCallSession(ws, stream_sid)
                active_call = session
                log.info("Twilio PSTN call connected (stream %s)",
                         (stream_sid or "?")[:12])
                audio_task = asyncio.create_task(session.audio_loop())
                # Luffy speaks first on a phone call (the app waits for
                # the user; a phone caller expects a greeting).
                session.turn_gen = 1
                session.active_gen = 1
                asyncio.create_task(
                    session.speak_reply(TWILIO_GREETING, 1))
                continue
            if session is None:
                continue  # media before a validated start is dropped
            if event == "media":
                payload = (data.get("media") or {}).get("payload") or ""
                try:
                    mulaw = base64.b64decode(payload)
                except Exception:
                    continue
                pcm16, in_state = _mulaw_to_pcm16k(mulaw, in_state)
                try:
                    session.audio_q.put_nowait(pcm16)
                except asyncio.QueueFull:
                    pass
            elif event == "dtmf":
                log.info("Twilio DTMF: %s",
                         (data.get("dtmf") or {}).get("digit"))
            elif event == "stop":
                log.info("Twilio stream stopped")
                break
    except WebSocketDisconnect:
        log.info("Twilio websocket disconnected")
    except RuntimeError as e:
        log.info("Twilio websocket disconnected (%s)", e)
    except Exception as e:
        log.warning("Twilio ws handler error: %s", e)
    finally:
        if audio_task is not None:
            audio_task.cancel()
        if session is not None:
            try:
                await session.end_call("twilio stream ended")
            except Exception:
                pass
            if active_call is session:
                active_call = None


@app.websocket("/luffy-call/twilio")
async def ws_twilio(ws: WebSocket):
    await handle_twilio_ws(ws)


@app.websocket("/twilio")
async def ws_twilio_alias(ws: WebSocket):
    await handle_twilio_ws(ws)


@app.get("/twilio/status")
@app.get("/luffy-call/twilio/status")
async def twilio_status():
    """No secrets, no numbers, no CallSids — counts only."""
    return {"twilio_route": True,
            "active_call": active_call is not None,
            "allowlisted_calls": len(_twilio_allowlist())}


# ---- Plivo PSTN bridge --------------------------------------------------
class PlivoCallSession(CallSession):
    """CallSession over a Plivo audio stream. Differences from the app:
    - No app UI: JSON control messages (state/transcript/...) are
      dropped, except stop_audio which becomes a Plivo `clearAudio`.
    - Outbound PCM is resampled 16 kHz -> 8 kHz, mulaw-encoded, and
      sent as 20 ms `playAudio` events.
    - Inbound mulaw is decoded by handle_plivo_ws and fed to audio_q.
    - Same PSTN caveat as Twilio: no app-side AEC, so Luffy's own
      voice can echo back and trip barge-in. The existing
      TTS_IGNORE_MS / BARGE_MIN_SPEECH_MS guards are the only
      defence; if it false-fires on the real test, tune those,
      do not add word lists.
    """

    def __init__(self, ws: WebSocket, stream_id: str):
        super().__init__(ws)
        self.stream_id = stream_id
        self._out_state = None  # audioop ratecv state (16k -> 8k)

    async def send(self, obj: dict):
        if obj.get("type") == "stop_audio":
            try:
                await self.ws.send_text(json.dumps(
                    {"event": "clearAudio", "streamId": self.stream_id}))
            except Exception:
                pass
        # every other app-UI message is dropped: Plivo only accepts
        # playAudio / clearAudio events, and the phone has no UI.

    async def send_audio_pcm(self, chunk: bytes):
        mulaw, self._out_state = _pcm16k_to_mulaw8k(chunk, self._out_state)
        # playAudio messages carry 20 ms each (160 mulaw bytes @8k).
        for i in range(0, len(mulaw), 160):
            payload = base64.b64encode(mulaw[i:i + 160]).decode()
            await self.ws.send_text(json.dumps(
                {"event": "playAudio",
                 "media": {"contentType": "audio/x-mulaw;rate=8000",
                           "sampleRate": 8000,
                           "payload": payload}}))


async def handle_plivo_ws(ws: WebSocket):
    """Plivo audio streaming handler. Auth = callId allowlist only.
    Plivo sends JSON text events: start / media / dtmf / stop.
    The start event carries callId + streamId under `start`."""
    global active_call
    await ws.accept()
    stream_id = None
    call_id = None
    session = None
    audio_task = None
    in_state = None  # audioop ratecv state (8k -> 16k)
    try:
        while True:
            msg = await ws.receive()
            if "text" not in msg or msg["text"] is None:
                continue
            try:
                data = json.loads(msg["text"])
            except json.JSONDecodeError:
                continue
            event = data.get("event")
            if event == "connected":
                continue
            if event == "start":
                start = data.get("start", {}) or {}
                stream_id = start.get("streamId") or data.get("streamId")
                call_id = start.get("callId") or data.get("callId")
                if not (_plivo_call_allowed(call_id)
                        or _plivo_inbound_allowed(start, data)):
                    log.warning("Plivo stream rejected: callId not in "
                                "allowlist and caller not verified "
                                "(stream %s)",
                                (stream_id or "?")[:12])
                    await ws.close(code=4401)
                    return
                if active_call is not None:
                    await ws.close(code=1013)
                    return
                session = PlivoCallSession(ws, stream_id)
                active_call = session
                log.info("Plivo PSTN call connected (stream %s)",
                         (stream_id or "?")[:12])
                audio_task = asyncio.create_task(session.audio_loop())
                # Luffy speaks first on a phone call (the app waits for
                # the user; a phone caller expects a greeting).
                session.turn_gen = 1
                session.active_gen = 1
                asyncio.create_task(
                    session.speak_reply(PLIVO_GREETING, 1))
                continue
            if session is None:
                continue  # media before a validated start is dropped
            if event == "media":
                payload = (data.get("media") or {}).get("payload") or ""
                try:
                    mulaw = base64.b64decode(payload)
                except Exception:
                    continue
                pcm16, in_state = _mulaw_to_pcm16k(mulaw, in_state)
                try:
                    session.audio_q.put_nowait(pcm16)
                except asyncio.QueueFull:
                    pass
            elif event == "dtmf":
                log.info("Plivo DTMF: %s",
                         (data.get("dtmf") or {}).get("digit"))
            elif event == "stop":
                log.info("Plivo stream stopped")
                break
    except WebSocketDisconnect:
        log.info("Plivo websocket disconnected")
    except RuntimeError as e:
        log.info("Plivo websocket disconnected (%s)", e)
    except Exception as e:
        log.warning("Plivo ws handler error: %s", e)
    finally:
        if audio_task is not None:
            audio_task.cancel()
        if session is not None:
            try:
                await session.end_call("plivo stream ended")
            except Exception:
                pass
            if active_call is session:
                active_call = None


@app.websocket("/luffy-call/plivo")
async def ws_plivo(ws: WebSocket):
    await handle_plivo_ws(ws)


@app.websocket("/plivo")
async def ws_plivo_alias(ws: WebSocket):
    await handle_plivo_ws(ws)


@app.get("/plivo/status")
@app.get("/luffy-call/plivo/status")
async def plivo_status():
    """No secrets, no numbers, no call UUIDs — counts only."""
    return {"plivo_route": True,
            "active_call": active_call is not None,
            "allowlisted_calls": len(_plivo_allowlist())}


# Plivo Answer URLs. Plivo fetches the AnswerUrl with POST by default
# (same as Twilio), so these accept POST as well as GET — a static
# file server returning 405 on POST is the failure seen on the first
# two Twilio test calls. Phase 1 (/answer-say) speaks a test message
# via <Speak>; Phase 2 (/answer) opens the live audio stream.
_PLIVO_STREAM_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Response><Stream bidirectional="true" keepCallAlive="true" '
    'contentType="audio/x-mulaw;rate=8000">'
    'wss://prateek-antseed.duckdns.org/luffy-call/plivo'
    '</Stream></Response>'
)
_PLIVO_SAY_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Response><Speak>Hey, it is Luffy, calling from your '
    'Plivo number. This is a test call. If you can hear me, the Plivo '
    'setup works. Talk soon.</Speak></Response>'
)


@app.api_route("/luffy-call/plivo/answer", methods=["GET", "POST"])
@app.api_route("/plivo/answer", methods=["GET", "POST"])
async def plivo_answer():
    return Response(content=_PLIVO_STREAM_XML, media_type="text/xml")


@app.api_route("/luffy-call/plivo/answer-say", methods=["GET", "POST"])
@app.api_route("/plivo/answer-say", methods=["GET", "POST"])
async def plivo_answer_say():
    return Response(content=_PLIVO_SAY_XML, media_type="text/xml")


# TwiML for Twilio outbound calls. Twilio fetches the Url with POST by
# default, and trial accounts cannot set Method=GET, so these must
# accept POST as well as GET. A static file server returns 405 on POST,
# which is exactly the "could not reach the server" failure seen on
# the first two Phase 1 test calls.
_PHASE1_TWIML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Response><Say voice="alice">Hey, it is Luffy, calling '
    'from your Twilio trial. This is a test call. If you can hear me, '
    'the Twilio setup works. Talk soon.</Say></Response>'
)
_PHASE2_TWIML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Response><Stream url="wss://prateek-antseed.duckdns.org/'
    'luffy-call/twilio"/></Response>'
)


@app.api_route("/twiml/phase1", methods=["GET", "POST"])
@app.api_route("/luffy-call/twiml/phase1", methods=["GET", "POST"])
@app.api_route("/phase1", methods=["GET", "POST"])
async def twiml_phase1():
    return Response(content=_PHASE1_TWIML, media_type="text/xml")


@app.api_route("/twiml/phase2", methods=["GET", "POST"])
@app.api_route("/luffy-call/twiml/phase2", methods=["GET", "POST"])
@app.api_route("/phase2", methods=["GET", "POST"])
async def twiml_phase2():
    return Response(content=_PHASE2_TWIML, media_type="text/xml")

def main():
    load_models()
    log.info("Luffy Call LIVE listening on %s:%d (token fp %s)",
             HOST, PORT, TOKEN_FP)
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")

if __name__ == "__main__":
    main()
