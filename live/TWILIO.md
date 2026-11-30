# Twilio PSTN call-out — build + verification status

Date: 2026-11-29. Plan: `twilio-callout-plan.md`. Trial account: "My First
Twilio Account", Limited trial, 30 days left, 75 free voice minutes,
max 10 min/call, Prateek's Indian mobile already verified as a tester.

**UPDATE (2026-11-29, after this doc was first written): keys ARE
stored** in `~/workspace/orchestrator/gateway-credentials` (0600) as
`TWILIO_ACCOUNT_SID` + `TWILIO_AUTH_TOKEN`. **Phase 1 PASSED**
(2026-11-29 15:09 IST, CallSid CA241ece…, 14 s — Prateek heard the
message, "it gave me and said reply"). **Phase 2 is BLOCKED on the
trial**: the live test (CallSid CA6fc163…, 6 s) never reached the
server and Prateek heard "it isn't possible in trial account" —
`<Stream>` is blocked on Twilio trial accounts. The live bridge
moved to Plivo — see `PLIVO.md`. Do NOT dial Twilio again unless
the account is upgraded.

## What was built (2026-11-29)

### Phase 1 — `twilio_out.py` (new, 9.3 KB)
- stdlib + `requests` (honours proxy env). Loads SID/token only from
  `gateway-credentials` (env fallback for local testing). Never prints
  or logs either value; numbers shown masked (last 2 digits only).
- `--list-numbers`: OutgoingCallerIds (verified destinations) +
  IncomingPhoneNumbers (trial From number).
- `--create-bin phase1|phase2`: creates a Twilio-hosted TwiML Bin.
  Phase 1 TwiML: `<Say voice="alice">` short test message.
  Phase 2 TwiML: `<Stream url="wss://prateek-antseed.duckdns.org/luffy-call/twilio"/>`.
- `--call-phase1` / `--call-phase2`: places a real call, writes the
  returned CallSid to `twilio_allowlist.json` (0600, 10-min expiry).
  **Do not run these until Prateek agrees a test time.**
- Verified so far: `--help` works; `--list-numbers` with no keys exits
  cleanly with "Twilio keys incomplete…" and prints no values.
  API calls, number fetch, TwiML Bin creation, and any dial are
  **untested — blocked on keys**.

### Phase 2 — `server.py` (edited, live server restarted)
- New WS routes `@app.websocket("/luffy-call/twilio")` and alias
  `/twilio`, plus `GET /twilio/status` (counts only, no secrets/numbers).
- `TwilioCallSession(CallSession)`: reuses the whole pipeline
  (Silero VAD → faster-whisper tiny → DeepSeek v4.1 via FreePi →
  TTS → barge-in) and the `active_call` slot, so app and PSTN calls
  can never overlap. App-UI JSON messages are dropped (Twilio only
  accepts media/clear/mark); `stop_audio` becomes a Twilio `clear`.
- Audio: mulaw 8 kHz <-> PCM 16 kHz via `audioop` (present in the
  3.12 venv: `ulaw2lin`/`lin2ulaw`/`ratecv`), numpy fallback if
  audioop is ever removed. Outbound TTS PCM is split into 20 ms
  media messages; inbound media frames feed `session.audio_q`.
- Auth: CallSid allowlist from `twilio_allowlist.json` (written by
  `twilio_out.py` when placing a call, 10-min expiry). Unknown
  CallSid → close 4401. No Bearer token on this socket (Twilio
  cannot send one).
- On stream `start`, Luffy speaks first (greeting warns about the
  10-min trial cap) — a phone caller expects a greeting; the app
  waits for the user instead.
- STT is confidence-gated only. **No hotwords / word-fix / fuzzy
  tricks were added** (v2.2.1 rule kept).

### Caddy on Azure (DONE, verified)
- Backup: `/etc/caddy/antseed.caddy.bak-twilio-20261129`.
- Added before the generic `/luffy-call/*` block:
  ```caddy
  # Twilio PSTN bridge (WSS): Twilio Media Streams -> Caddy -> tunnel -> this VM :8092.
  # `handle` (NOT handle_path) preserves the path, so the live server sees /luffy-call/twilio (distinct from the app's "/").
  handle /luffy-call/twilio {
      reverse_proxy 127.0.0.1:18092
  }
  ```
- `caddy validate` passed, `systemctl reload caddy` done, service
  `active`. No tunnel change (same 18092 → 8092).
- Rollback: `sudo cp /etc/caddy/antseed.caddy.bak-twilio-20261129
  /etc/caddy/antseed.caddy && sudo systemctl reload caddy`.

## Verification done (2026-11-29, no dial)

| Check | Result |
|---|---|
| `py_compile` server.py + twilio_out.py | PASS |
| mulaw roundtrip (1 s 440 Hz sine) | corr 1.0, RMS ratio 0.997; 20 ms frames 160 B mulaw / 640 B PCM (1-sample resample edge, negligible) |
| Live server restarted (new code) | `/health` ok, uptime fresh, `token_fp` unchanged |
| `GET /twilio/status` | `{"twilio_route": true, "active_call": false, "allowlisted_calls": 0}` |
| App WS local (`ws://127.0.0.1:8092/`, Bearer) | state listening → pong → end OK (no regression) |
| Twilio WS local, fake CallSid | closed 4401 on both `/luffy-call/twilio` and `/twilio` |
| Public `GET /luffy-call/health` | 200 (after Caddy reload) |
| Public app WSS (`wss://…/luffy-call/live`) | state listening → pong → end OK (relay regression check) |
| Public Twilio WSS, fake CallSid | closed 4401 — Caddy → tunnel → server → auth gate, end to end |
| No secrets in new/edited files | key-name literals only; no values anywhere; allowlist file does not exist yet (no call placed) |

## Still untested (superseded — see PLIVO.md)

1. `--list-numbers` — done after keys were stored (verified numbers
   + trial number fetched, masked).
2. Phase 1 — **PASSED** 2026-11-29 15:09 IST (see update at top).
3. Phase 2 — **BLOCKED on trial** (see update at top). Live bridge
   moved to Plivo; do not retry Twilio streaming on this trial.

## Honest note: what Twilio does and does NOT fix

Prateek asked whether giving the number fixes Luffy Call's problems
(bad hearing, bad interface). Answer:
- **Fixes ringing**: a real phone ring, not a push notification.
  **Fixes interface**: the normal phone dialer — no app UI at all.
- **Does NOT fix hearing**: same faster-whisper tiny STT, same VAD,
  same confidence gating. PSTN audio is 8 kHz narrowband (worse than
  the app's 16 kHz mic), and PSTN has no app-side AEC, so Luffy's own
  voice may echo back and trip barge-in. If it false-fires, tune
  `TTS_IGNORE_MS` / `BARGE_MIN_SPEECH_MS` — do not add word lists.
- Turns will feel slow: relay RTT is already ~340–490 ms and the
  measured live-turn floor is ~2.9 s before any PSTN overhead.
  The 10-min trial cap ends the call mid-talk; the greeting warns him.
