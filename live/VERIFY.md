# Luffy Call LIVE — verification log

Date: 2026-11-27. All numbers measured on this VM (Hatch agent VM,
4 vCPU nominal, **1.5 shared vCPU for this cell**, ~8 GB RAM).
Test clips: `tests/clips/clip1–3.wav` — English sentences rendered
with the TTS CLI itself, 16 kHz mono, 3.4–4.7 s each.

Live-turn tests used a Python WebSocket client (`tests/test_ws_client.py`)
speaking the exact `PROTOCOL.md` protocol (20 ms PCM frames in real
time, header auth) against the server on `127.0.0.1:8092`. A local
sink (`/tmp/sink.py`, `POST /api/message` → 201) stood in for the real
slow API so no test message could ring Prateek's phone; the POST
format (path, Bearer auth, `{"text": ...}` body) was verified
byte-for-byte against the sink, and the real handler in
`~/workspace/luffy-call/server/server.js` was read and matches.
No live POST to the real slow API was ever made.

## Step 3 — VAD + STT

### Parakeet TDT 0.6B INT8 streaming — FAILS on this VM (do not use live)

Model: `csukuangfj2/sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-streaming-560ms`
(encoder 654 MB). Loads in ~4.5 s. Transcripts are excellent
(only punctuation/casing diffs on all 3 clips), but speed is fatal:

| threads | clip1 RTF | clip2 RTF | clip3 RTF |
|---|---|---|---|
| 1 | 1.83 | — | — |
| 2 | 2.26 | 2.99 | 2.79 |
| 4 | 6.36 | 6.82 | 6.67 |

RTF > 1 means slower than real time; more threads made it *slower*
(CPU-starved cell, ONNX oversubscription). Design gate was
<400 ms/segment. **Parakeet is NOT the live STT here.** Model files
kept in `models/` for a re-test on a bigger machine.

### faster-whisper `tiny` INT8 — PASS, live STT

| | clip1 | clip2 | clip3 |
|---|---|---|---|
| RTF | 0.14–0.18 | 0.12–0.15 | 0.14 |
| wall | 0.6–0.8 s | 0.6–0.7 s | 0.6 s |
| load | ~1–2 s | | |

Transcripts with `initial_prompt="Luffy, Eclipse, Prateek, Hyderabad,
Vasavi, tbpp, AERIS-TWIN, Dusk Run, Solstice Drift."` are **perfect
on all 3 clips** (without the prompt: "Lofi", "HydroBod").
`base` is also fine (RTF 0.28–0.52, load ~43 s first time) but worse
on proper nouns ("How was", "HydraBod") and slower — tiny stays.

Note: `faster-whisper`'s `av` decode is broken here (`av` rejects the
`metadata_errors` kwarg), so the server passes float arrays, not file
paths. That is the only workaround needed.

### Silero VAD — PASS

`sherpa-onnx` `VoiceActivityDetector`, threshold 0.5, 512-sample
windows. Detects 93–94/105 speech windows on clip1, first detection
~window 12 (~0.38 s in — the clip starts soft). Works across turns
without popping its segment queue. Model: 1.8 MB from
`raw.githubusercontent.com/snakers4/silero-vad/v4.0` (the
`github.com/.../raw/master` URL returns an HTML page, and the
HuggingFace resolve returned "Invalid username or password" — both
dead ends are documented so nobody retries them blindly).

## Step 4 — LLM + TTS chain (text in → first audio)

`tests/test_llm_tts.py`, FreePi only:

| Stage | Measured |
|---|---|
| LLM TTFT (v4.1 Flash, FreePi, 1 sentence) | 1.07–1.53 s (Step 0 median was ~1.08 s; variance is real) |
| TTS first PCM byte (`tts speak --stream` → ffmpeg) | 0.66–0.86 s |
| Chain text-in → first audio | **~1.9–2.4 s** (TTFT + TTS-first; sentence boundary already inside the TTFT window) |
| TTS render speed | 6.26 s of audio in 1.62 s wall (faster than real time — hence the pacing fix, §Step 5) |

Target was <1.5 s for the chain. **Missed**: TTFT alone is ~1.1 s
and TTS first audio ~0.8 s, so the floor is ~1.9 s. The chain itself
works; the target was optimistic for FreePi.

Two real bugs found here and fixed in the server:
1. **Summary came back empty** with `max_tokens=120`: FreePi's v4.1
   route streams `reasoning_content` deltas before `content` (same
   disease as DeepAI, smaller). 120 tokens are eaten by reasoning.
   Fix: chat `max_tokens=200`, summary `max_tokens=400`, and only
   `delta.content` is read. Verified: summary now returns 3 lines.
2. **First reply hallucinated Eclipse as the Java IDE** ("open-source
   platform for building Java development tools") when the system
   prompt lacked the project card. The cards in `context.py` fix this
   — the live turn below answered Eclipse correctly.

## Step 5 — full pipeline (WebSocket, Python test client)

### Full turn — PASS with a caveat

Clip1 ("Hi Luffy, how is the Eclipse project going today?"):

| Run | STT | Turn latency (last mic frame → first audio) |
|---|---|---|
| before endpoint fixes | 0.88 s, transcript clipped to "See how is…" (pre-roll too short) | 4.29 s |
| after fixes (500 ms pre-roll, 500 ms endpoint silence, 100 ms VAD tick) | 0.77 s, transcript "Hi Luffy, how was the Eclipse project going today?" | **3.18 s** |
| final build (pacing + concurrency fixes) | 0.71–0.73 s | **2.88 s** |

Breakdown of the 2.88 s: endpointing + STT ~1.15 s, LLM TTFT
~1.0 s, TTS first audio ~0.7 s. **Target <2.5 s: MISSED by ~0.4 s.**
The floor on this stack is ~2.9 s; getting under 2.5 s would need a
faster LLM route (TTFT <0.6 s) or streaming STT partials, neither of
which exists free right now. The reply itself was correct and short
("Nothing new from me until you finish live testing and report
back." — 10.4 s of audio, played in real time after pacing).

### Barge-in — PASS (after fixing two real bugs)

Measured: **`stop_audio` arrived 342 ms after the interrupt audio
started** (target <300 ms from speech onset). The VAD needs 350 ms
of continuous speech to declare a barge-in, so 342 ms from first
interrupt frame is effectively at the target — the design's <300 ms
is only beatable with a shorter VAD window, which risks false
barge-ins. Treat 342 ms as the honest number.

Bugs found and fixed during this test:
1. **TTS was not paced**: the server streamed a 3 s sentence in
   ~0.3 s of wall time (TTS renders faster than real time), so the
   server thought it had finished speaking while the phone was still
   playing. Fix: PCM chunks are now paced to real time in
   `TTSSpeaker.speak` — "speaking" now matches audible playback.
2. **The VAD loop stalled for the whole turn** (4.36 s gap, 78 mic
   frames queued): `_endpoint` awaited `handle_turn`, which runs the
   entire LLM + paced-TTS turn inside the audio-loop task. Mic frames
   queued up and were only processed after the reply ended — so no
   barge-in could ever fire. Fix: endpoints run as background tasks,
   turns carry a generation counter, and `barge_in` invalidates the
   old generation so a stale turn can never resume speaking.
   Found via an `AUDIO LOOP LAG` watchdog log (kept in the server).

### Handoff (long task) — PASS

Typed turn "Can you build me a report on the weather in Hyderabad
for tomorrow?" → server sent `{"type":"handoff", "message_id":
"sink-test-id"}` to the client AND `POST /api/message` with
`[live-call handoff] ...` + Bearer auth to the sink (verified in the
sink log). Spoken reply: "Got it — I'll do it and ring you when it's
done."

### Call-end write-back — PASS

On `end`/disconnect the server POSTs `[live-call] Call transcript +
summary:` with the verbatim turns and a real 3-line summary
("Asked: … / Decided: … / Open: …") to the slow store. Verified in
the sink log. One early run produced `Summary: (none)` — that was
the `max_tokens=120` reasoning bug above, fixed since.

### Disconnect / reconnect — PASS

Two back-to-back connections (ping/pong each) work, server stays up,
`/health` stays `{"ok": true}`. One bug found and fixed: after
hangup the server stayed "busy" for seconds while the summary was
being written, so an immediate reconnect got `1013 busy`. Fix:
the call slot is freed at the *start* of `end_call`, before the
summary + POST.

### Paths / protocol — PASS

- WS at `/` **and** `/live` both accept connections (verified with
  header auth + ping/pong). Per the Azure-side relay update, Caddy
  strips `/luffy-call/live`, so the server must serve `/` — it does.
- `GET /test` serves the browser test client (HTTP 200).
- `GET /health` and `GET /stats` work, no auth, no token in output
  (only a 12-char token fingerprint).

## Step 7 pieces (in the server, verified where noted)

- Cards: `context.py` — Luffy card + project card, total 2,199 bytes
  with empty history (measured), far under the 8 KB cap.
- Rolling summary: every 6 turns, background task, verified working.
- Tool allowlist: long-task handoff (verified), memory/file/web tools
  are **not yet implemented** — the server answers from the cards and
  hands off anything long. (The task's <500 ms / <1 s / <3 s tool
  budgets are therefore not yet measured; do not claim them.)
- Mute: `{"type":"mute"}` supported and echoed; not exercised with
  a live mic (no browser run yet).

## Resource use

- Server process RSS at idle (models loaded): **~191 MB**.
- VM available memory during tests: ~870–1,800 MB (varies with other
  agents' processes). No OOM. Do not run Gradle builds during calls.

## v2.2 — STT fix, timed callback, mini-Muse tools (2026-11-28)

Why: two live calls 04:47/04:54 UTC garbled him ("Call me, grow, I do
not understand. Write me, call you." / "standing into Kualya after 2
minutes"), and "ring me in two minutes" (heard correctly once at
04:48) never rang — no timer feature existed, AND the handoff POST
that would have carried it failed with an SSL error.

### A. STT — tiny STAYS (measured, not guessed)

Test set: 10 TTS phrases ("call me", "ring me in two minutes",
"call me in 2 minutes", "Eclipse", "Prateek", ...), clean AND
phone-degraded (bandpass 300–3400 Hz + pink noise + 0.7 volume).
Exact-match counts undercount (digit/word + "?" diffs); semantically
every config got the words right on every clip.

| config | clean mean/max RTF | degraded mean/max RTF |
|---|---|---|
| tiny beam=1 old prompt (prod) | 0.42 / 0.98 | 0.43 / 0.88 |
| tiny beam=5 new prompt | 0.45 / 0.90 | 0.45 / 0.96 |
| base beam=1 new prompt | 0.82 / 1.68 | — |
| base beam=5 new prompt | — | 0.75 / 1.31 |

Base is ~2x slower (short clips RTF >1.3: a 0.84 s "call me" takes
1.1 s) and buys NO accuracy on these phrases. Small was not tested:
it is bigger than base and would be slower still. **tiny stays.**
Production STT from the real calls: 0.57–2.23 s for 1.5–4.5 s audio
(RTF 0.13–0.62 — CPU-contention variance on this cell).
Changes in server.py: beam_size=5, hotwords
("call me, ring me, Eclipse, Prateek, Luffy"), expanded
initial_prompt with the call/ring phrases, correction map
(calwe→call me, kualya→call you, "standing into"→"call me", ...).
Honest note: on synthetic audio tiny was already perfect. The real
garbling likely comes from phone audio itself — accent + talking over
Luffy's speaker (echo) + 4G — which no model swap here fixes. The
fuzzy callback detector (§B) is the safety net for intent.
Live audio turn (clip "call me in 2 minutes"): STT 0.72 s, transcript
"Call me in 2 minutes.", first audio 1.85 s.

### B. Timed callback — "ring me / call me in N minutes"

- Detector `parse_callback` (server.py): fuzzy — number words or
  digits + minute/second, call/ring-ish token (exact or difflib
  ≥0.6) OR "after/in N minutes" in a short utterance. Catches the
  mangled real transcript ("standing into Kualya after 2 minutes"
  → 120 s, after the correction map). Bare "call me"/"ring me" with
  no time defaults to 2 minutes; "ring me when it's done" is NOT a
  callback (that is the long-task handoff); "I was on a call for 2
  minutes" is correctly ignored (past-tense report). Unit checks
  14/14 (one case was my wrong expectation, not a code bug).
- Luffy confirms in-call ("Okay, I'll ring you in 2 minutes.") and
  the job is persisted to `live/callbacks.json` — survives restarts
  and the call ending. One pending job at a time: a new request
  REPLACES the old one, so saying it twice never double-rings.
- Firing: `live/check_callbacks.py`, run every minute from
  `server-watchdog.sh` (same luffy-call-live-watchdog cron — NO new
  cron). Does the exact slow-flow ring from cron-body.md: POST
  /api/message → TTS voice note → scp → POST /api/reply → POST
  /api/ring. Flock-guarded, 3 attempts, then dead. Due-check
  granularity ~1 min, so a "2 minute" ring lands in 2–3 min.
- **Verified end-to-end, ONE real ring:** test job (1 min) fired
  05:05:56 UTC 2026-11-28 — message `mmwzy5xit3e0255` created, TTS
  `callback-mmwzy5xit3e0255.mp3` (67 KB) uploaded, reply posted,
  /api/ring returned `fcm: {sent: 1, failed: 0, pruned: 0}`. The
  spoken message was clearly flagged as a test. A second job from
  the WS audio test was CANCELLED before firing (no second ring).
- Bugs found during verification: check_callbacks.py logged every
  line twice (stdout redirect + file append) — fixed to one write
  path; dry-run used to bump the attempt counter — fixed.

### C. Mini-Muse tools + handoff (and a proxy bug)

- **Proxy bug (root cause of the missed handoff):** aiohttp's
  default `ClientSession()` IGNORES proxy env vars (`trust_env`
  defaults to False) — every `slow_post` from the live server died
  with `SSL: WRONG_VERSION_NUMBER`. Verified: default session FAILS,
  `trust_env=True` → 200. Fixed in `slow_post` AND `llm_stream`.
  This is why the 04:48 handoff never reached the slow store.
- Handoff verified against a local sink: POST /api/message with
  Bearer auth + "[live-call handoff] ..." body → 201. First REAL
  handoff (his next long request in a live call) is still the
  remaining live proof; the watch flow picking it up is the same
  flow the callback ring just proved end-to-end.
- Fast tools (in-call, `fast_tools` in server.py): memory grep over
  ~/MEMORY.md + ~/memory/ (secret lines skipped), file read under
  ~/workspace (secret names rejected), DuckDuckGo lite web search.
  Live text turns: "how is the Eclipse project going?" → "Seven
  PRs are merged — last one was the chat-first brain rebuild — and
  the next PR waits till you finish live testing and report back."
  (first audio 1.96 s); "what is the status of Dusk Run?" →
  "the horizon-stripe fix is still unverified, and Stage 2 is
  waiting on your word." (first audio 3.20 s, TTFT 1.03 s). File
  read is implemented but not exercised live. Web search is
  BEST-EFFORT ONLY: DDG lite returns a 202 "anomaly" (bot-check)
  page roughly half the time through this proxy, and
  html.duckduckgo.com is 0/3 — failure just means no tool note,
  never blocks the turn (4 s timeout, only on external-looking
  questions).
- **Transcript write-back MOVED:** call-end transcripts now go to
  `live/calls/call-YYYYMMDD-HHMMSS.md`, NOT the slow message queue.
  The watch cron treats every unanswered message as a task to answer
  + ring, so posting transcripts there would ring him after every
  call. Two test transcripts were marked answered by hand in the VM
  store before this change; verified the queue is now empty after a
  call and the file is written instead. Handoffs still go through
  slow_post (they ARE tasks for the watch flow).

## NOT verified (needs a real phone / browser)

- **Web test client in a real browser** (mic + speaker): the HTML is
  served and the WS protocol it speaks was verified with the Python
  client, but no browser has run it yet.
- **Real phone**: echo / AEC behaviour, 4G latency, the public
  `wss://prateek-antseed.duckdns.org/luffy-call/live` path end to
  end (tunnel + Caddy were verified by the Azure side, not from here).
- **False-barge-in rate** on real speech/backchannels ("hmm", "yeah").
- **Mute/speaker buttons** on Android (no Android build in this task).
- Tool calls (memory search / file read / web search) — not built.
