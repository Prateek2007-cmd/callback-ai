[CallbackAI quickstart](../README.md)

# Luffy Call LIVE — voice server (this VM)

Live phone-call mode for Luffy Call: Prateek talks, Luffy answers in a
few seconds, either can interrupt the other mid-sentence. One call at
a time, on this VM only. The Android app and Azure relay are separate
pieces — this directory is the server only.

## Run

```bash
cd ~/workspace/luffy-call/live
./start.sh            # or: ./venv/bin/python server.py
```

Listens on `127.0.0.1:8092`. Stop with Ctrl-C, or `fuser -k 8092/tcp`.

- `GET /health` — `{"ok": true, ...}` (no auth)
- `GET /test` — browser test client (mic + speaker)
- `GET /stats` — last turn timings
- WebSocket at **`/`** (and `/live` for direct local tests).
  Caddy on Azure strips `/luffy-call/live`, so the public URL
  `wss://prateek-antseed.duckdns.org/luffy-call/live` maps to `/` here.

Auth: Bearer token, same as the slow API — read from
`~/workspace/luffy-call/secret` at startup (or `LUFFY_CALL_TOKEN`).
Header `Authorization: Bearer <token>`, or first message
`{"type":"auth","token":"..."}`. Never printed or logged.

## Pipeline

```
mic PCM 16 kHz mono → Silero VAD → faster-whisper tiny (segment STT)
  → DeepSeek v4.1 Flash streaming (FreePi :8452, FreePi ONLY)
  → sentence-chunked Muse TTS CLI --stream → ffmpeg → PCM 16 kHz mono
```

Barge-in: VAD runs even while TTS plays (250 ms to count as speech,
350 ms while Luffy is speaking, ~100 ms ignored after TTS starts).
On barge-in the server kills TTS at once, aborts the LLM stream,
sends `stop_audio` + `barge_in`, and truncates the saved turn at the
last fully-spoken sentence. TTS audio is paced to real time so the
server's "speaking" state matches what the phone is actually playing.

Memory (§3 of the design): `context.py` — Luffy card + project card
(<8 KB total), last ~6 turns verbatim, rolling summary every 6 turns.
Long tasks are NOT done live: keyword match → enqueue in the slow
store (`POST /api/message`, `[live-call handoff]`) and say "I'll do
it and ring you when it's done". At call end the transcript + 3-line
summary are written back (`[live-call] ...`). Audio frames are
transient — processed, discarded, never recorded.

## Files

| File | What it is |
|---|---|
| `server.py` | The server. FastAPI + plain asyncio pipeline. |
| `context.py` | Luffy card, project card, long-task patterns, handoff reply. |
| `PROTOCOL.md` | **The wire contract for the Android builder.** Read it first. |
| `test-client.html` | Browser test client, served at `/test`. |
| `requirements.txt` | pip deps (pipecat-ai is installed but the transport is hand-rolled — see below). |
| `start.sh` | Start script. |
| `VERIFY.md` | Measured numbers for every step, incl. what failed. |
| `tests/` | `test_vad_stt.py`, `test_stt_compare.py`, `test_llm_tts.py`, `test_ws_client.py`, `clips/` (3 TTS-made test clips). |
| `models/` | `parakeet-int8-streaming-560ms/` (654 MB, kept for re-test), `silero-vad/silero_vad.onnx`. |
| `venv/` | Python 3.12 venv. |

## Why not Pipecat's transport / Parakeet (honest)

- **pipecat-ai 1.17.0 IS installed**, but its FastAPI WebSocket
  transport speaks Pipecat's own frame protocol. The Android client
  needs the simple custom protocol in `PROTOCOL.md`, so the transport
  here is a plain FastAPI WebSocket with an explicit asyncio pipeline
  using the same building blocks (Silero VAD, streaming LLM, TTS CLI).
- **Parakeet failed on this VM**: streaming RTF 1.8–6.8 on this cell
  (1.5 shared vCPU) — unusable live. faster-whisper `tiny` INT8 is
  the live STT: RTF 0.14–0.18, near-perfect transcripts with an
  `initial_prompt` of names. See `VERIFY.md` for the numbers.

## Env vars

| Var | Default | Meaning |
|---|---|---|
| `LUFFY_LIVE_PORT` | `8092` | Listen port. |
| `LUFFY_CALL_TOKEN` | (reads `~/workspace/luffy-call/secret`) | Bearer token. |
| `LUFFY_SLOW_API` | `https://prateek-antseed.duckdns.org/luffy-call/api/message` | Slow-store POST target for handoffs + call-end write-back. |
| `FREEPI_URL` | `http://127.0.0.1:8452/v1/chat/completions` | LLM endpoint. FreePi only — DeepAI is NOT used for live turns (reasoning burn, TTFT 2–4.4 s). |
| `LIVE_DEBUG_VAD` | (off) | Set to `1` to log every VAD speech window. |

## Known limits (measured, not guessed)

- Full turn (user stops → first audio): **~2.9–3.2 s**, above the
  2.5 s target. Floor is LLM TTFT (~1.0–1.5 s) + TTS first audio
  (~0.7–0.9 s) + endpointing/STT (~1.1 s). See `VERIFY.md`.
- Barge-in: **~342 ms** from interrupt-audio start to `stop_audio`.
- One call at a time; second caller gets `busy` (1013).
- No Opus in v1 (raw PCM). No partial transcripts. No echo
  cancellation server-side — Android AEC is the main defence.
- The server holds ~1 GB RAM with models loaded; do not run Gradle
  builds during live calls.
