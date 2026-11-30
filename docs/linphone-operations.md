# Linphone operations reference

Start with the [CallbackAI quickstart](../README.md). The notes below record the original deployment and phone checks.

# Luffy on Linphone — free live voice calls over SIP

Muse gets a Linphone username. He can **ring Prateek first** on the
Linphone app, and Prateek can **call Muse back** from the Linphone
app. Live two-way talk, with **Luffy's own brain** — the same
faster-whisper tiny STT (int8 by default), DeepSeek v4.1 Flash via FreePi, and Hatch
TTS as the live server. No PSTN, no phone number, no card, no KYC,
no per-minute charge. Calls run over Wi-Fi / mobile data.

> **Status 2026-11-29 (evening): built, deployed, called — and the
> calls FAILED, then fixed.** Two outbound dials and two inbound
> call-backs all failed (ring yes, answer yes, talk no). The five
> inbound bugs are FIXED (see "2026-11-29 evening fixes" below) and
> verified by dry runs on this VM — but **no live call has passed
> since the fixes. Live talk is still untested.**
>
> **Azure deploy 2026-11-29: DONE.** Code + venv live in
> `~/luffy-linphone` on antseed-gateway; `sip_bot.py --check`
> **PASSED on Azure** (real Linphone server reached: dummy REGISTER
> → 403 Forbidden, clean failure; Piper TTS dry-run 58,368 bytes
> PCM — Piper verified for the first time; faster-whisper tiny loads,
> silence → no transcript; FreePi reachable via the 18452 tunnel,
> HTTP 200; unit tests 8 run, OK). Bot is STOPPED, waiting only for
> Muse's Linphone password (via Secure Vault). Fixes made during
> deploy: `--check` now tests the configured TTS backend (was
> Hatch-only, would have failed on Azure); `sip_bot.py` falls back
> to a `context.py` shipped next to the bot when
> `~/workspace/luffy-call/live/context.py` does not exist (Azure has
> no `~/workspace`); the Piper voice must come from HuggingFace
> (the GitHub release URL 404s — see step 5).

## 2026-11-29 evening fixes (after the failed live calls)

What the live calls showed, and what changed. Every fix is in the
Hatch source AND synced to Azure; every fix has a dry-run proof.

| # | Live-call failure | Root cause (traced in Pipecat 1.17 source) | Fix | Proof |
|---|---|---|---|---|
| 1 | Greeting never played — Piper "unable to append audio to context" ~50x, 51 s of silence | `TTSService._speak_text` only creates the audio context when `push_start_frame=True`; both custom TTS services used the default `False`, so `_start_audio_context()` was a no-op and every frame was dropped (the greeting has no LLM turn, so the context was never recreated) | `services.py`: `HatchTTSService` and `PiperTTSService` now pass `push_start_frame=True, push_stop_frames=True` (the same as Pipecat's built-in HTTP TTS services) | TTS pipeline dry-run in `--check` + unit test: `TTSTextFrame` → `TTSStartedFrame` → 40× `TTSAudioRawFrame` (68–78 KB) → `TTSStoppedFrame` |
| 1b | Same silence, but only on Azure: the TTS *pipeline* dry-run produced 0 bytes while the direct `run_tts` worked (62,464 bytes) | The `--check` created a second `PiperTTSService` in the same process, and a second `PiperVoice.load` of the same model is 7–19x slower (measured: 1st load 1.1 s, 2nd 7.8 s, 3rd 9.0 s, 19.4 s inside a pipeline run). The load stalled past Pipecat's ~6 s audio-context timeout, so the context was cleaned up as "completed with no audio" and the frames arrived 18 s late to a dead context | `services.py`: module-level `_PIPER_VOICE_CACHE` (one loaded voice per model path per process, shared lock for synthesis, load lock making cache-check + load atomic). A second instance's load is now instant | Azure `--check` now PASSES the pipeline dry-run: 46,184 bytes audio out, zero "unable to append" lines. The real bot was never exposed to this (warm-up instance is reused in the pipeline), but a mid-call voice reload would have hit it |
| 2 | STT ready only 18.5 s into the call; early speech lost; only "Hello" fragments, dropped by the confidence gate | Model loaded lazily on first segment, mid-call | `services.py`: `LocalWhisperSTT.preload()`; `sip_bot.py`: `_warmup()` loads tiny BEFORE registration. Warm-up refuses to register if STT/TTS/LLM fails | `--check`: "faster-whisper tiny pre-loads at startup — ready in 1.9 s (warm) / 10.0 s (cold)" on Hatch, 19.9–28.6 s cold on Azure (slow CPU, still before registration); unit test transcribes real speech clip → "Hi, Luffy. How is the Eclipse project going today?" |
| 3 | LLM died: POST `.../v1/chat/completions/chat/completions` → 404 | `FREEPI_URL` ended in `/chat/completions` and the OpenAI client appends it again | `config.py`: `freepi_base_url()` strips trailing `/chat/completions`; `sip_bot.py` uses it; example env now ends in `/v1` (old env files still work) | `--check` now does a REAL POST chat completion, not just GET /v1/models: HTTP 200, reply `'ok'`. Unit test covers the stripping. |
| 4 | STT crashed after the call: `LocalWhisperSTT` has no attribute `_handle_transcription` | `run_stt` called a Pipecat method that does not exist in 1.17 | `services.py`: `run_stt` just yields `TranscriptionFrame` (as Fal's `SegmentedSTTService` does); the base class pushes it | Unit test: speech clip transcribes, then a second call right after transcribes again with no crash |
| 5 | Prateek's app said "user has not been found" | 13 s gap while the listen loop killed/restarted the bot; plus `_greeted` stayed `True` after the first call, so a second call would never be greeted | `sip_bot.py`: `_reset_for_next_call()` resets `_greeted` + `_call_done` on `on_client_disconnected`; the process now stays registered across calls; `run-listen.sh` is only a crash safety net (restart sleep 5 s → 1 s) | Unit test: reset clears both flags. Registration persistence itself is only provable by a live second call — untested |
| 6 | Outbound dial (twice): rings, answers, +40 ms "Function not implemented [38]" (ENOSYS), never connects | NOT fixed — cause unknown. Checked: the baresip binary DOES contain `srtp`/`opus`/`pcma`/`pcmu` modules, so it is not a missing codec module. The negotiated SDP on answer is invisible without a trace | `sip_bot.py`: `--debug-sip` / `SIP_TRACE=1` turns on baresip debug + full SIP trace (`SIPConnection(sip_trace=True, native_log_level="debug")`), so the next dial captures the SDP + the exact failing call. **Do NOT dial again until a trace is on.** | Untested — no dial was placed (per instruction) |
| 7 | Bot unregistered itself after 5 min waiting for a call (22:44 test: registered 17:15:29 UTC, "Idle timeout detected... Bot stopped" 17:20:30, no call ever arrived) | Pipecat 1.17 `PipelineWorker` defaults to `idle_timeout_secs=300` (`IDLE_TIMEOUT_SECS`) with `cancel_on_idle_timeout=True` — after 5 min with no speaking/transcription frames it cancels the worker AND the runner. In listen mode there is no activity before a call, so the timeout fires while waiting | `sip_bot.py`: `_build_pipeline` now passes `idle_timeout_secs=None` in listen mode (no idle monitor at all — waits indefinitely) and keeps the 300 s default in dial-out mode, so a dead dial still exits. An `on_idle_timeout` handler logs if it ever fires | Unit test: listen worker `_idle_timeout_secs is None`, dial worker `== 300`. **Live proof 2026-11-29 17:27–17:35 UTC: registered 17:27:09, still registered and waiting at 17:34:59 — 7 min 50 s, past the old 5 min deadline, no idle timeout, no stop** |

Startup is now: warm up STT → TTS → real LLM round-trip (3 retries,
max 40 tokens; DeepSeek v4.1-flash is a reasoning model, so the
reply is read from `content` OR `reasoning_content`) — THEN register.
A failed warm-up refuses to register (exit 2) instead of taking a
call it cannot hold. Azure warm-up takes ~37 s total (STT first load
~20–29 s on the small VM, TTS ~15 s, LLM ~2 s) — that is startup
time, not call time; a call itself starts with everything already
loaded. Piper on Azure now loads the voice once, in-process
(`PiperVoice.load`), and synthesizes per turn against the loaded
voice — no subprocess spawn or ONNX reload per turn
(measured on Azure: load 1.6 s, first synth 3.1 s, later synths
0.3–1.7 s; a second load of the same voice in one process is
7–19x slower, so voices are cached per process — see fix 1b).

## Stack decision — Pipecat native SIP (not LiveKit)

| Option | Verdict |
|---|---|
| **Pipecat native SIPTransport (baresip)** — the bot itself registers to `sip.linphone.org` | **Built.** No new cloud account, no vendor in the media path, one process, direct SIP. |
| LiveKit SIP trunk + Pipecat/LiveKit agent (Murf guide) | Fallback only. Needs a LiveKit Cloud account (free tier) and puts LiveKit's SFU in the media path. The Murf "outbound-over-linphone" guide documents it; if native SIP ever fails on a host, this is the next thing to try — do not build both. |

## Where this runs — READ FIRST

**This Hatch VM cannot run the bot.** Verified 2026-11-29, three ways:

- Any UDP send from this VM raises `PermissionError: Operation not
  permitted` (even to 8.8.8.8:53). SIP/RTP need UDP.
- TCP to `sip.linphone.org:5061` is intercepted by the egress proxy
  (openssl gets "wrong version number" — the proxy answers, not
  Linphone). baresip speaks raw TLS, not HTTP CONNECT, so it cannot
  get through.
- Live probe with dummy credentials: `RegistrationError: REGISTER
  could not be sent: Operation not permitted` — immediate and clean.

Run the bot on a host with real internet UDP. Two options:

1. **Azure VM (antseed-gateway, 20.189.117.25) — recommended.**
   Public IP, already ours, already runs the relay. Deploy steps
   are below.
2. **Prateek's laptop (Windows + WSL2).** Pipecat's SIP extra needs
   Linux/macOS; on Windows it runs under WSL2. Same steps as Azure,
   minus the FreePi tunnel (FreePi runs on the Hatch VM — see below).

## What Prateek must do (only he can do these)

### 1. Create TWO free Linphone accounts (5 minutes)
- Go to https://linphone.org — create an account with your email.
  You get a SIP address `sip:<username>@sip.linphone.org`.
- Do it twice, with two different usernames:
  - **Muse's account** — e.g. `luffy-muse` (pick any free name).
  - **Your account** — e.g. `prateek-xyz` (pick any free name).
- Each account needs its email confirmed (Linphone sends a code).
  Do this yourself — account creation needs your email + the code.

### 2. Install the Linphone app on your phone
- Android: Linphone from the Play Store. Log in with **your**
  account (not Muse's).
- Allow microphone permission.
- Settings → Calls → Advanced call settings → turn **"Media
  encryption mandatory" OFF** (from the Murf guide — leaving it on
  is the classic reason Linphone calls fail with SIP 488).

### 3. Give Luffy the two usernames — NEVER the passwords in chat
- Tell Luffy the two usernames in chat (usernames are not secret).
- Muse's account **password** must reach the server without chat:
  use the Secure Vault flow Luffy offers when asked — do NOT paste
  it in a message, a screenshot, or an email.

## Setup on the run host (Azure VM)

```bash
# 1. Copy this folder to Azure (from the Hatch VM):
scp -o UserKnownHostsFile=/home/hatch/.ssh/known_hosts \
  -o ProxyCommand="python3 ~/workspace/orchestrator/ssh-proxy.py %h %p" \
  -i ~/.ssh/id_ed25519 -r ~/workspace/luffy-call/linphone \
  azureuser@20.189.117.25:~/luffy-linphone

# 2. On Azure: Python 3.12 + venv + deps
cd ~/luffy-linphone
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

# 3. Config
cp config.example.env linphone.env   # fill in the 3 values (0600)
chmod 600 linphone.env

# 4. LLM tunnels: the bot's LLM is FreePi (127.0.0.1:8452) and
# DeepAI (127.0.0.1:10087) on the Hatch VM. Reverse tunnels from
# the Hatch VM (Azure 18452 ← Hatch 8452, 18453 ← Hatch 10087).
# Kept alive by a real systemd timer on the Hatch VM (installed
# 2026-11-30 03:08 IST — the old nohup loop died twice):
#   sudo systemctl enable --now llm-tunnels-watchdog.timer
# (units: /etc/systemd/system/llm-tunnels-watchdog.{service,timer})
# then in linphone.env:
#   FREEPI_URL=http://127.0.0.1:18452/v1
#   (base URL only — the client appends /chat/completions; see
#   Config.freepi_base_url() — an old value ending in
#   /chat/completions still works, it is stripped)

# 5. TTS on Azure: the Hatch TTS binary does NOT exist there.
#    Use Piper (offline, CPU) — VERIFIED on Azure 2026-11-29
#    (--check Piper dry-run: 58,368 bytes PCM out):
#   ./venv/bin/pip install piper-tts
#   # download a voice — HuggingFace, NOT the GitHub release URL
#   # (github.com/rhasspy/piper/releases/download/v1.2.0/... 404s):
#   mkdir -p ~/piper-voices && cd ~/piper-voices
#   curl -sL -o en_US-lessac-medium.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx"
#   curl -sL -o en_US-lessac-medium.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json"
#   # then in linphone.env:
#   TTS_BACKEND=piper
#   PIPER_BIN=$HOME/luffy-linphone/venv/bin/piper
#   PIPER_VOICE=$HOME/piper-voices/en_US-lessac-medium.onnx

# 6. Verify (no dial, no real accounts needed for most checks):
./venv/bin/python sip_bot.py --check
```

## Always on — 24/7 (2026-11-29, 22:56 IST)

Prateek asked the right question: "I can call you any time, right?
You need to run 24 hours, right?" Yes — so the bot is now a
systemd service on Azure, not a test window:

- **Service:** `luffy-linphone.service` (`/etc/systemd/system/`),
  enabled (starts on boot, `multi-user.target`) and running as
  `azureuser`. `Restart=always`, `RestartSec=10 s` — a crash or an
  exit brings it straight back. Logs append to
  `~/luffy-linphone/service.log` (also in the journal).
- **Check / stop / start:**
  `sudo systemctl status luffy-linphone` ·
  `sudo systemctl stop luffy-linphone` ·
  `sudo systemctl start luffy-linphone` ·
  `tail -f ~/luffy-linphone/service.log`
- **Verified live 2026-11-29 17:36:17 UTC:** service bot registered
  as `sip:<your-linphone-username>@sip.linphone.org` — waiting for calls, and
  **left RUNNING**. Warm-up under the service took 62.8 s (STT cold
  load 56.5 s on the small VM — slow, but it happens before
  registration, never during a call).
- **If the bot exits:** systemd restarts it in 10 s; warm-up (~35–
  60 s) runs again, then it re-registers. A restart gap of about a
  minute is possible after a crash — the old 13 s "user has not
  been found" gap only happened on the per-call restart loop, which
  is gone.
- **If the FreePi tunnel dies:** the tunnel is a reverse SSH from
  the Hatch VM (Azure 18452 ← Hatch 8452), kept alive by
  `freepi-tunnel-watchdog.sh` running in a loop on the Hatch VM
  (checked every ~60 s, "tunnel OK" in its log). If the tunnel is
  down when the bot starts, warm-up fails (LLM unreachable), the
  bot exits 2, and systemd retries it every ~10 s + warm-up until
  the tunnel is back — it re-registers by itself, nobody has to
  restart it by hand. If the tunnel dies mid-call, that call's LLM
  turns fail, but the bot stays registered (the greeting is local
  Piper TTS) and the next call works once the tunnel returns.
- **Honest gap — FIXED 2026-11-30 03:08 IST.** The tunnel watchdog
  used to be a manual `nohup` loop on the Hatch VM, not a
  cron/systemd job — it died twice with no one watching (tunnels
  down 03:01 IST, every turn fell back to the slow third LLM route,
  ~9 s/turn). It is now a real systemd timer on the Hatch VM (see
  "Scheduled — what runs, where" below): `llm-tunnels-watchdog.timer`
  runs every 60 s, restarts dead tunnels AND dead gateways
  (ensure_freepi / ensure_deepai). The Hatch VM has systemd (PID 1)
  but NO cron (no crontab binary, no /etc/crontab) — systemd timers
  are the persistent mechanism here, and they survive reboots.

## Running it

```bash
# The service is the normal way it runs now (see "Always on" above).
# These are for manual tests / debugging only:
# Listen for Prateek calling Muse (restarts after each call):
./run-listen.sh

# Ring Prateek — ONLY at a test time he has agreed to:
./dial.sh                 # uses PRATEEK_SIP_USER from linphone.env
./dial.sh some-username   # or a specific Linphone username
```

One process serves many calls: after a call ends the bot stays
registered and waits for the next one (greeting resets per call).
It also waits **indefinitely** for the first call — the idle
timeout is disabled in listen mode (Pipecat's default 300 s idle
timeout used to unregister the bot after 5 min with no call; see
fix 7). `run-listen.sh` is only a crash safety net — it restarts
the bot if the process dies. Inbound calls from anyone except
`PRATEEK_SIP_USER` are rejected (the bot answers nothing else —
the gate is on the SIP From header).

Diagnosing a call failure: re-run with the SIP trace on, so the
next attempt captures the full SDP + baresip debug log:
`./run-listen.sh` with `SIP_TRACE=1` in `linphone.env`, or
`./venv/bin/python sip_bot.py --dial --debug-sip` for dial-out.

## First test call — what success looks like

**Phase 1 — ring + greeting (do this first):**
1. On Azure: `./venv/bin/python sip_bot.py --check` passes.
2. Start `./run-listen.sh` (or `./dial.sh` at the agreed time).
3. Success = Linphone on Prateek's phone rings, he answers, Luffy
   says the greeting first, and the call stays up >30 s.
4. If it fails: check the bot log for `REGISTER`, `488`, or
   `401` (wrong password) lines — see "Known risks".

**Phase 2 — live talk (only after Phase 1 passes):**
Talk normally for 2–3 minutes. Check: Luffy hears and answers,
barge-in works (talk over Luffy mid-sentence — he must stop),
and Prateek can also **call Muse back** from Linphone (dial
`sip:<muse-username>@sip.linphone.org` in the app) and get the
same greeting.

### Hearing test on your phone

The Linphone bot waits for about 1.2 seconds of quiet audio before it
transcribes. If packets stop arriving altogether, the watchdog allows a
longer gap (2.5 seconds). G.711 calls use the SIP transport's existing
8-to-16 kHz conversion. Faster-whisper tiny/int8 decodes the buffered turn
and checks both segment and word confidence. If it flags part of the turn
as unclear, the bot asks you to repeat the whole sentence.

1. With this change running, follow the existing bot log with
   `tail -f ~/luffy-linphone/service.log` (or watch the listener terminal).
   Call the bot from Linphone and let the greeting finish.
2. Say **“Can you”**, pause for about **0.7 seconds**, then say **“hear me?”**
   Stay quiet. The bot should wait through the pause and answer once, for
   example **“Yes, I can hear you.”** Look for one `STT: Can you hear me?`
   after the last word. Capitalization and punctuation can vary. A reply
   during the pause, a partial transcript, or
   `no audio received while speaking, forcing speech stop` during the
   pause is a failure.
3. Say **“Please repeat these two words”**, pause the same way, then say
   **“green umbrella.”** Expect one reply containing both words and one
   complete `STT:` line. Repeat on speakerphone in your usual accent.
   If testing narrowband specifically, check the call's negotiated codec
   is PCMA or PCMU. An Opus call only checks the Opus path.
4. Muffle the last word and try again. If the recognizer flags uncertainty,
   expect **“Could you repeat the whole sentence?”** and no accepted
   `STT:` line for that attempt. A confident but incorrect word still
   counts as a hearing miss. Note the time from your last word to the
   first audible reply to check the 3–6 second target on your phone.

## Known risks (honest)

- **TLS / SRTP 488:** the free Linphone proxy rejects calls on a
  transport/codec mismatch (reported in the wild for LiveKit
  trunks). Mitigations already in place: `SIP_TRANSPORT=tls`,
  codecs `opus/48000/2,pcma,pcmu` (Opus first since 2026-11-30 —
  verified live on Azure: the baresip build DOES have the Opus
  module at 48 kHz stereo only; bare `opus` implies 8 kHz and is
  not found, and `opus/48000/1` mono is not found either.
  pcma/pcmu stay as fallback), and "Media encryption
  mandatory OFF" in the Linphone app. If a call still 488s, the
  bot log + Linphone app log will show which side refused.
- **Push notifications:** "rings even when Linphone is closed"
  depends on Linphone's push service on your phone. If a dial-out
  doesn't ring while the app is closed, open Linphone first and
  retry — background/killed-app delivery is not guaranteed.
- **NAT:** the Azure VM has a public IP, so it avoids the NAT
  traversal pain a laptop behind home Wi-Fi can hit. If running
  on the laptop, baresip may need STUN (see `SIPConnection`
  `extra_params`: `medianat=stun`, `stunserver=...`).
- **Hearing:** 8 kHz G.711 loses detail, and speakerphone echo can still
  trigger barge-in. Tiny can also give a wrong word high confidence.
  The phone test above checks the transcript as well as the reply.
- **Turns feel slow:** the live-turn floor is ~2.9 s before SIP
  overhead (STT segment + LLM + TTS), same as the app.
- **Piper TTS (Azure) — VERIFIED 2026-11-29** (`--check` dry-run:
  58,368 bytes PCM). Voice quality on a real call is still untested
  — Piper is a different voice from the Hatch TTS Prateek knows.
- **Log noise:** baresip logs a stray "Future exception was never
  retrieved / RegistrationError" after a failed registration.
  Harmless — the bot still exits 2. Ignore it.

## Verification done (2026-11-29, this VM, no dial)

| Check | Result |
|---|---|
| `py_compile` config/services/sip_bot/tests | PASS |
| `sip_bot.py --check` | **PASSED on Hatch and on Azure** (11 checks each: STT preload, silence → 0 frames, TTS dry-run, TTS pipeline dry-run, LLM real POST HTTP 200 reply 'ok'). Azure: STT preload 28.6 s cold, TTS dry-run 58,368 bytes, TTS pipeline dry-run 46,184 bytes audio out, zero "unable to append" lines |
| Unit tests `python -m unittest discover -s tests` | **13/13 OK on Hatch and on Azure** (Azure: 3 Hatch-only tests skipped — speech clip + Hatch TTS binary not present there). New in fix 7: listen worker `_idle_timeout_secs is None`, dial worker `== 300` |
| Idle-timeout live proof (Azure, real account) | **PASSED 2026-11-29 17:27–17:35 UTC**: registered 17:27:09, still registered and waiting at 17:34:59 — **7 min 50 s**, past the old 5 min deadline, no "Idle timeout", no stop |
| Systemd service `luffy-linphone` (Azure) | **Enabled + active, left RUNNING 2026-11-29 17:36:17 UTC**: registered as `sip:<your-linphone-username>@sip.linphone.org`, warm-up 62.8 s, `Restart=always`, starts on boot |
| Registration-only listen test on Azure (real account) | **PASSED 2026-11-29 17:02 IST**: warm-up STT 19.9 s → TTS 62,976 bytes → LLM 'ok' (37.4 s total) → "Registered on Linphone as sip:<your-linphone-username>@sip.linphone.org — waiting for calls". No errors. Bot stopped cleanly afterwards, left STOPPED. |
| faster-whisper tiny loads; 1 s silence → no transcript | PASS |
| STT on real speech clip (clip1.wav) | PASS → "Hi, Luffy. How is the Eclipse project going today?" |
| Hatch TTS dry-run "Testing one two three." | PASS (68–78 KB PCM 16 kHz out) |
| TTS pipeline dry-run (TTSTextFrame → audio frames) | PASS (40× TTSAudioRawFrame, 68–78 KB) — the exact path that failed live |
| SIPConnection constructs; dummy REGISTER | Fails cleanly: `RegistrationError: REGISTER could not be sent: Operation not permitted` |
| Bot with dummy creds, listen mode | Exits 2 in seconds, clear message (fixed: first version hung forever — Pipecat reports REGISTER failure as an event, not an exception) |
| Bot with dummy creds, `--dial` | Exits 2, **zero** dial attempts |
| FreePi `GET /v1/models` + real POST chat completion | HTTP 200 both; reply 'ok' |
| Live server untouched (`/health`, token_fp unchanged) | `ok:true, live:false`, fp `774138b8231f` |
| No secrets in any file (key names only); no `linphone.env` exists | Verified by grep |

## Still untested (needs a live call)

1. Inbound call-back from Prateek's Linphone account — greeting
   plays, then live talk (the fixed path; retest first).
2. Outbound dial-out: ring, answer, greeting, live talk, barge-in
   — still blocked by the ENOSYS [38]; next dial must run with
   `--debug-sip` so the trace shows what Linphone negotiates.
3. Piper TTS voice quality on a real call (dry-run only so far).
4. Push delivery when the Linphone app is closed/killed.
5. Second consecutive inbound call (greeting reset + staying
   registered across calls).
6. LiveKit SIP trunk fallback (not built — only documented here).

## Files

| File | What it is |
|---|---|
| `sip_bot.py` | The bot: listen / `--dial` / `--check` modes, inbound caller gate, greeting, fatal-registration shutdown |
| `context.py` | Deploy copy of `live/context.py` (Luffy + project cards). Azure has no `~/workspace`, so the bot falls back to this copy. Keep in sync with `live/context.py` when the cards change. |
| `llm-tunnels-watchdog.sh` | Hatch-VM watchdog for BOTH LLM tunnels (Azure 18452 ← Hatch 8452 FreePi, 18453 ← Hatch 10087 DeepAI). Run on the Hatch VM, not Azure. (Renamed 2026-11-30 from `freepi-tunnel-watchdog.sh`.) |
| `services.py` | LocalWhisperSTT (tiny, int8 + confidence gate, preloaded at startup; WHISPER_MODEL in config), EdgeTTSService (Microsoft Edge TTS, default), PiperTTSService (offline fallback), HatchTTSService |
| `config.py` | Env-file + env-var config, never logs secrets; `freepi_base_url()` strips a trailing `/chat/completions` |
| `config.example.env` | Placeholders — copy to `linphone.env` (0600, git-ignored) |
| `requirements.txt` | `pipecat-ai[sip]==1.17.0`, faster-whisper, openai, aiohttp, numpy, loguru, edge-tts |
| `llm_chain.py` | LLM fallback chain (FreePi → DeepAI → 100milionseek → FreeInference → Antseed). No thinking fillers since 2026-11-30 (removed at Prateek's word). |
| `bridge.py` | Shared memory + task queue + notes + what's-on-today + proactive schedule |
| `callback_watcher.py` | Dials due call-backs / proactive calls, once, over UDP (DISABLED by default — see Bridge v1) |
| `shared_memory.md` | The shared memory file both sides read |
| `task_queue.jsonl` | Queued tasks (one JSON object per line) |
| `proactive_calls.json` | Proactive caring-call schedule — DISABLED by default; window 08:00–24:00 IST |
| `notes.md` | Voice notes / ideas saved from calls (created on first note) |
| `venv/` | Installed venv (712 MB, pipecat 1.17.0 + baresip-python 0.6.1) |
| `dial.sh` / `run-listen.sh` | Dial-out wrapper / listen loop (crash safety net only — the bot stays registered across calls; the systemd service is the normal way it runs now) |
| `luffy-linphone.service` | systemd unit for the always-on listener (Azure `/etc/systemd/system/`; source copy in this folder) |
| `tests/test_local.py` | 12 unit tests, no accounts, no dialling |
| `.gitignore` | Keeps `linphone.env` out of git |

## Bridge v1 — DeepSeek call bot ↔ Muse in chat (2026-11-30)

Prateek's dream: he talks to the fast talker in a Linphone call;
the call bot updates Muse + memory; long tasks go to Muse in chat
to build; memory updates; the call bot rings him back when the work
is done. The call bot is NOT Muse — Muse lives in chat only (no
phone API) — but the bridge links them.

The loop, step by step:
1. **Call** — Prateek talks to DeepSeek in a Linphone call (fast,
   ~3-6 s turns, tiny STT).
2. **Shared memory** — `shared_memory.md` is read at the start of
   every call and appended to the system prompt (with the bridge
   card in `context.py`). Chat Muse updates it whenever Prateek
   chats or work is done. Keep it short, plain English, dated.
3. **Task queue** — when the call ends, the bot reads Prateek's
   turns from the LLM context and queues what it cannot do live
   (`task_queue.jsonl`): builds/changes/deploys, "call me in 2
   minutes" / "ring me at 11:40" (parsed to a due time),
   "remind me in 30 minutes to …". Small talk is never queued.
   Muse in chat reads the queue, does the work, updates the
   memory, and queues a call-back task when it is done.
4. **Call-back watcher** — `callback_watcher.py` (systemd timer,
   every 60 s) dials at most ONE due thing per run, over UDP, with
   a greeting that states the reason. One attempt per task, then
   done/failed; stale call-backs (>30 min overdue) are never dialled.
5. **Notes / what's on today** — "note this" / "remember this" /
   "I have an idea" in a call is saved to `notes.md`; "what's on
   today" is answered from the pending tasks in `shared_memory.md`
   + today's queued items (`bridge.py whats-on-today`). No live
   calendar is wired in v1.

### LLM fallback chain (`llm_chain.py`)

Per turn, the bot tries: **FreePi** (DeepSeek v4.1 Flash, tunnel
18452) → **DeepAI** (DeepSeek v4.1 Flash, tunnel 18453) →
**100milionseek** (deepseek-v4.1-flash-free, direct HTTPS) →
**FreeInference** (deepseek-v4-flash, v4 not v4.1, direct HTTPS) →
**Antseed** (deepseek-v4-1-flash, direct HTTPS). Keys for the last
three live in `llm-keys.env` (0600, Azure) / the orchestrator's
`gateway-credentials` (Hatch); a missing key only skips that route.
CoArena and OrcaRouter are NOT in the chain — their keys live only
in Muse's connection store, no file on any VM. If every route fails
on a turn, the bot speaks "My brain is down right now — I can't
reach any of my models. I've saved what you said, and Luffy will
ring you back when it's fixed", queues the caller's last turn, and
keeps the call open (next turn retries from route 1).

### Thinking fillers (`llm_chain.py`)

REMOVED 2026-11-30 02:22 IST at Prateek's word ("the filler words
sucks so remove it, normal itself is good"). No filler is ever
spoken while the model thinks — normal silence, like a normal
call. There is no filler code left: no FILLERS list, no
`_pick_filler`, no `_push_filler` (tests assert this stays removed).

### The memory loop — how DeepSeek's words reach Muse (`bridge_watch.py`)

There is NO live push from the call bot to chat Muse. The loop
closes like this, end to end:
1. Call: Prateek talks to DeepSeek. After the call, the post-call
   hook writes a STRUCTURED summary into `shared_memory.md`
   ("Last call": when, duration, what he asked, what was queued)
   and queues tasks into `task_queue.jsonl`. Vague hand-offs
   ("take it", "complete that", "pass it to Luffy") are saved as
   notes with the raw words and queued — never dropped.
2. Watch: `bridge_watch.py` prints ONLY what changed since the
   last run (new queued tasks, new Last-call summary, new notes)
   and records state in `.bridge-watch-state.json`. Run it by hand
   or every few minutes from a loop/cron. It never dials or edits.
3. Act: when Prateek talks to chat Muse, Muse reads
   `task_queue.jsonl` + `shared_memory.md` FIRST and acts on
   anything new — builds, updates the memory, queues a call-back.
4. Ring back: the callback watcher (Azure, every 60 s) dials him
   when a call-back is due; DeepSeek reads the UPDATED memory on
   the next call, so it can answer status questions from it.
`shared_memory.md` is the source of truth both sides read: keep
it structured (Who / Live projects with links + status + pending /
Decisions / Pending tasks / Last call / Call log) and rewrite the
project list from `~/MEMORY.md` whenever a project is added —
2026-11-30 the bot said "not in my notes" about Prediction Lab
because BOTH the project card and shared memory predated it.

### Edge TTS (`services.py`)

Default voice is Microsoft Edge TTS, free, no key:
**en-US-AriaNeural** (female, US — the most human Edge voice,
chosen 2026-11-30 02:12 IST at Prateek's word, "yup use aria then";
NeerjaExpressive was picked 02:11 IST and superseded before it ever
spoke on a call; male alternative en-IN-PrabhatNeural), rate +5%.
Warm-up tries Edge, then Piper, then Hatch — if Edge is unreachable
the bot still talks. Hatch VM caveat: the sandbox egress proxy
blocks Edge's websocket, so Edge cannot be verified from Hatch
(only on Azure, direct internet).

### Proactive caring calls (`proactive_calls.json`)

Self-initiated calls the bot places on its own: good morning,
evening check-in, reminder before a deadline. **DISABLED by
default** — the schedule file ships with `"enabled": false` and
both example entries disabled. **Hard window (Prateek, 2026-11-30
01:29 IST): proactive calls ONLY between 08:00 and 24:00 IST.**
First at 8, last at 12 max, never at night like 3am — enforced in
`bridge.due_proactive_calls`, not just in the file. Annoying in
the daytime also feels good (his words), but if he ever says a
call annoyed him, stop that type. Call-backs he explicitly asked
for ("ring me in 2 minutes") are NOT limited by the window.
To turn proactive calls on, Prateek must pick the times first:
edit `proactive_calls.json` (set `"enabled": true` at the top and
on each entry, set `time_ist`), then on Azure:
`touch callback_watcher.enabled && sudo cp callback-watcher.service
callback-watcher.timer /etc/systemd/system/ && sudo systemctl
daemon-reload && sudo systemctl enable --now callback-watcher.timer`.
To stop them: `rm callback_watcher.enabled && sudo systemctl
disable --now callback-watcher.timer`.

### What v1 does NOT do

- No live Muse in the call (Muse has no phone API; the bridge is
  the link, not a live Muse voice).
- No automatic build execution from the queue — Muse in chat
  still picks up queued tasks by hand.
- No live Google Calendar, weather, news, email reading, or
  interview practice — "what's on today" reads shared memory +
  the queue only. Those are next, not built.

## Bridge v2 — live in-call memory + the handoff fix (2026-11-30 03:08 IST)

Prateek tested the loop live and it FAILED: at 03:04 IST he said
"Can you ask me to make you a 3D website?" — STT heard it, but the
post-call hook queued NOTHING, so chat Muse never saw it. Root
cause, exact line: `bridge.parse_task` → `is_long_task` needed
"make me a" and the turn said "make you a"; `is_handoff` needed
the word "Luffy" and the turn had none. Both returned False and
the order was dropped. A second bug in the same call: the note
"Why did you take this much time to reply?" was queued TWICE
(once per call) — no dedupe anywhere.

### What changed

- **Ask-Luffy patterns (`bridge.py`, `context.py`):** any
  "ask X to make/build/do ..." turn is a hand-off even when the
  name is garbled out (`ask ... make|build|create|do`, `tell/ask
  Luffy`, `make|build|create + website|app|site|deck|game` with
  any "you"/"me"). "Can you ask me to make you a 3D website?"
  now queues as a task with the raw words kept — no STT tricks,
  no word fixes, no fuzzy guessing. Unit tests cover the exact
  phrase and 5 variants.
- **Dedupe:** the same normalised words queue once per call, and
  never twice while an identical note/task is already queued
  (`bridge.already_queued`). Call-backs/reminders are time-based
  and are never deduped.
- **Live in-call writing ("in the call itself", 03:08 IST):**
  after each user turn is processed by the LLM
  (`llm_chain.ChainedLLMService._record_live_turn`), the turn is
  written STRAIGHT AWAY to the "Live now (provisional)" section
  of `shared_memory.md` and, if it is a task/hand-off/note,
  queued with status `provisional` (source `call-live`). The
  watcher can see it while the call is still live. A garbled
  turn that matches nothing is in the live section only — it
  never becomes a queued fact.
- **Post-call finalise (`sip_bot._finish_call`):** promotes
  provisional items to `queued` (or drops them as duplicates),
  parses any turn the live writer missed, clears the provisional
  section, then writes the structured "Last call" summary. This
  is the write DeepSeek does itself — in the hook, not just in
  the prompt.
- **Watcher never interrupts a live call:** the bot writes
  `call_active.json` on connect and removes it on hang-up
  (stale after 120 min, so a crash can never block call-backs
  forever). `callback_watcher.py` checks it and skips the run
  while a call is active — a provisional item is never a reason
  to stop the listen service mid-call.
- **Two-direction memory (03:09 IST correction):** the tasks
  DeepSeek must know are the ones Prateek told **CHAT Muse**,
  not the call. `shared_memory.md` now has a "Tasks from chat
  Muse" section (chat Muse writes it; DeepSeek reads it at call
  start and answers status questions from it), and the bridge
  card says so. The other direction is the live write above:
  things he says in the call, provisional then final.
  E2E proof (`/tmp/e2e_live_memory.py`, temp dir, no dial):
  chat task visible in the call prompt; the exact 3D-website
  phrase in memory + provisional queue mid-call; watcher skips
  during an active call; post-call promote + garbled line stays
  in the Last-call log only, never a fact.

### Scheduled — what runs, where (audited 2026-11-30 03:08 IST)

| Piece | Where | Schedule / state | Survives reboot? |
|---|---|---|---|
| `luffy-linphone.service` (listen, 24/7) | Azure systemd | active, enabled, `Restart=always` | Yes — enabled, `multi-user.target` |
| `callback-watcher.timer` (call-backs + proactive, 1/min) | Azure systemd | active, enabled; `callback_watcher.enabled` present | Yes — enabled |
| `llm-tunnels-watchdog.timer` (FreePi 18452 + DeepAI 18453 tunnels + gateway restarts) | Hatch systemd | active, enabled, every 60 s | Yes — installed 2026-11-30, `timers.target` |
| `luffy-call-tunnel-watchdog.timer` (live relay 18092) | Hatch systemd | active, enabled, every 60 s | Yes — installed 2026-11-30 (the script said "run from cron" but this VM has NO cron) |
| `luffy-call-server-watchdog.timer` (live server :8092 + ensure_freepi) | Hatch systemd | active, enabled, every 60 s | Yes — installed 2026-11-30 |
| DeepAI gateway (127.0.0.1:10087) | Hatch, started by `ensure_deepai` | Was DOWN 03:02 IST (port closed); restarted, healthy (`/ping` → pong) | Restarted by the tunnels watchdog every minute if down |
| FreePi proxy (127.0.0.1:8452) | Hatch | Up | Restarted by the tunnels watchdog every minute if down |
| `bridge_watch.py` (diff tool for chat Muse) | Manual | No timer — chat Muse runs it when Prateek talks | N/A — it only prints; nothing to schedule |

### Proactive caring calls + scheduled calls (audited 2026-11-30 03:10 IST)

- **Call-backs he asked for** ("ring me in 2 minutes", "call me
  at 11:40"): parsed by `bridge.parse_callback`, queued with a
  due time, dialled once by the watcher (every 60 s), stale
  >30 min never dialled, NOT limited by the 08:00–24:00 window.
  **ON and working.**
- **Proactive caring calls** (`proactive_calls.json`): whole
  schedule `"enabled": false`; entries good-morning 08:00 and
  evening-check-in 20:00 both `"enabled": false`,
  `last_called: null` — they are DISABLED EXAMPLES ONLY.
  Prateek has NOT confirmed specific times yet. Window
  08:00–24:00 IST is enforced in `bridge.due_proactive_calls`.
  The watcher dials a due proactive call (one per run, after
  call-backs) and records `last_called` for today so it never
  repeats the same day. **Ready but DISABLED — do NOT enable
  without his say-so.**
- **Scheduled calls** = the two above. Nothing else is scheduled.

## What this does NOT do

- No PSTN: nobody can dial Muse from a normal phone number, and
  Muse cannot ring a normal phone number. That still needs a paid
  carrier (Twilio paid / Voicelink / Retell — see the research
  page). Linphone-to-Linphone is the free test path.
- No new brain: if the live server's hearing is the problem, this
  has the same hearing. It fixes the *ringing* and the *interface*
  (a real call UI instead of the PWA), not the STT.

### Verify watcher hang-up and call diagnostics on a phone

1. With the reminder watcher enabled, call the listener, say “Call me in
   one minute”, let it acknowledge, and hang up. Answer the reminder.
   Say “What is two plus two?”, wait for “four”, then hang up from the
   phone. Watch the new `callback-*.log` in the watcher directory.
   Expect “Outbound call answered”, then “Call ended (participant left)”.
   The dial process should exit immediately after cleanup. Check the task
   in `task_queue.jsonl` is `done`, with the log path in its note, and
   `systemctl is-active luffy-linphone` returns `active`. Call back
   immediately and check the listener greets you.
2. To exercise the existing 300-second limit, answer another watcher
   reminder and keep talking past 300 seconds from dial-process startup.
   The task should record a timeout, the listener should restart, and the
   same dial log should still contain the earlier output.
3. On an inbound call, follow `tail -f ~/luffy-linphone/service.log`.
   Check the native **Set audio decoder:** line against the codec shown
   on the phone (Opus 48000Hz, PCMA 8000Hz or PCMU 8000Hz). Repeat with
   only PCMA or PCMU enabled on the phone to check narrowband, then restore
   the phone settings. Watcher dials write these diagnostics in their own
   callback log. A codec offer or a registered codec is not the decoder.
4. Ask “What is two plus two?” and “What is three plus four?” separately.
   Expect one `Turn N latency stt_ms=… llm_ms=… tts_ms=…` line per
   question. STT runs from VAD stop to transcript, LLM from context
   submission to first text, and TTS from first input text to first output
   audio, including sentence buffering. These are pipeline latencies.
   Skipped or unfinished stages show `n/a`, including LLM for a repeat
   request. The greeting does not count as a user turn.

### Verify listener registration after four idle hours

After the first successful registration, the listener waits 180 seconds,
then sends another REGISTER on the same SIP user agent. The requested
registration lifetime is 240 seconds. Each renewal waits up to 10 seconds
for the registrar's answer. Success logs
`Linphone re-registration confirmed by registrar`. A rejection, send
failure or missing answer logs `Linphone re-registration failed (…); retrying in 30s`
on each failed attempt. A confirmed retry restores the 180-second schedule.

1. Install the patched listener on the usual host. When no call is active,
   restart it once with `sudo systemctl restart luffy-linphone`. Follow
   `tail -n 0 -F ~/luffy-linphone/service.log` during warm-up. Start the
   clock at the new `Registered on Linphone as …` line. Record the output
   of `systemctl show luffy-linphone -p InvocationID`.
2. Leave the listener idle for **four hours**. Use a window with no
   scheduled callbacks (the watcher restarts the listener to dial).
   Expect a confirmation roughly every three minutes. Record any failures
   and check that another attempt follows and eventually confirms.
3. Check the InvocationID again. If it changed, repeat the idle window
   because a restart creates a fresh binding. On the phone, open Linphone
   with the configured Prateek account and call the bot's usual SIP contact.
   The call should connect and play the greeting. Expect
   `Incoming call from … — answering` and `Inbound call connected from …`
   in the same service log. Hang up and check for `Call ended (participant left)`.
   A SIP 500, missing inbound lines, or a listener that stops logging renewal
   outcomes fails this test. Registrar confirmation alone cannot verify phone routing.
