# Plivo PSTN call-out — build + verification status

Date: 2026-11-29. Plivo replaces Twilio for the live bridge: Twilio
trial accounts cannot use `<Stream>` (Phase 2 test 2026-11-29: call
connected for 6 s, no stream ever reached the server, Prateek heard
"not possible in trial account"). Plivo's trial includes audio
streaming. **No Plivo call has been placed. No test time has been
agreed yet — do NOT dial until Prateek gives one.**

## Account (verified live 2026-11-29)

- Org: prateekchintawar, US region, Free Trial, 27 days left,
  trial credit expires 27/12/2026.
- Cash credits: **$9.50** (was $10.00; $0.50 spent on the number).
- Number bought 2026-11-29: US number ending **13**, Flagler Beach,
  Florida, Fixed/Local, voice only, $0.50/month. SMS/MMS locked on
  trial — voice only.
- Auth ID + Auth Token verified live via Plivo API (HTTP 200,
  account "Prateek Chintawar", cash_credits 9.5) and stored ONLY in
  `~/workspace/orchestrator/gateway-credentials` (0600) as
  `PLIVO_AUTH_ID` + `PLIVO_AUTH_TOKEN`. Never in chat, memory, logs,
  code, or any other file. Note: the token is a 40-character string;
  it looks truncated on the dashboard but it IS the full token —
  the API call proved it.

## What was built (2026-11-29)

### Placer — `plivo_out.py` (new)
- stdlib + `requests` (honours proxy env). Loads Auth ID/token only
  from `gateway-credentials` (env fallback for local testing).
  Never prints or logs either value; numbers shown masked
  (last 2 digits only).
- `--account`: read-only account check (name, cash credits, type).
- `--list-numbers`: owned numbers via `GET /Number/` (note:
  `/PhoneNumber/` is the number *search* endpoint and 400s without
  `country_iso` — do not use it for owned numbers).
- `--call-phase1`: places a real call with Answer URL
  `.../luffy-call/plivo/answer-say` (`<Speak>` test message).
- `--call-phase2`: places a real call with Answer URL
  `.../luffy-call/plivo/answer` (live audio stream).
- Both call flags dial Prateek's verified mobile only (the only
  number this tool ever dials) from the Plivo US number, and write
  the returned `request_uuid` to `plivo_allowlist.json` (0600,
  10-min expiry). **Do not run these until Prateek agrees a test
  time.**
- Plivo API: HTTP Basic auth (Auth ID as username, Auth Token as
  password) at `https://api.plivo.com/v1/Account/<AuthID>/`.
  Calls are JSON: `POST /Call/ {"from","to","answer_url",
  "answer_method":"POST"}`.

### Bridge — `server.py` (edited, live server restarted)
- New WS routes `@app.websocket("/luffy-call/plivo")` and alias
  `/plivo`, plus `GET /plivo/status` and
  `GET /luffy-call/plivo/status` (counts only, no secrets/numbers).
- `PlivoCallSession(CallSession)`: reuses the whole pipeline
  (Silero VAD → faster-whisper tiny → DeepSeek v4.1 via FreePi →
  TTS → barge-in) and the `active_call` slot, so app, Twilio and
  Plivo calls can never overlap. App-UI JSON messages are dropped
  (Plivo only accepts `playAudio` / `clearAudio`); `stop_audio`
  becomes a Plivo `clearAudio` event.
- Protocol (Plivo audio streaming, verified against Plivo docs):
  `start` event carries `callId` + `streamId` under `start`;
  `media` events carry base64 mulaw 8 kHz under `media.payload`;
  `dtmf` / `stop` as usual. Outbound audio is `playAudio` events:
  `{"event":"playAudio","media":{"contentType":
  "audio/x-mulaw;rate=8000","sampleRate":8000,"payload": base64}}`,
  sent in 20 ms frames (160 mulaw bytes).
- Audio: mulaw 8 kHz <-> PCM 16 kHz via `audioop` (present in the
  3.12 venv), numpy fallback if audioop is ever removed — same
  converters as the Twilio bridge.
- Auth: callId allowlist from `plivo_allowlist.json` (written by
  `plivo_out.py` when placing a call, 10-min expiry). Unknown
  callId → close 4401. No Bearer token on this socket (Plivo
  cannot send one).
- On stream `start`, Luffy speaks first (greeting, no trial-cap
  warning — Plivo trial has no documented 10-min per-call cap).
- Answer URLs (GET and POST — Plivo fetches the AnswerUrl with
  POST by default; a static file server returning 405 on POST is
  the failure seen on the first two Twilio test calls):
  - `/luffy-call/plivo/answer` (alias `/plivo/answer`) →
    `<Response><Stream bidirectional="true" keepCallAlive="true"
    contentType="audio/x-mulaw;rate=8000">wss://prateek-antseed.
    duckdns.org/luffy-call/plivo</Stream></Response>`
  - `/luffy-call/plivo/answer-say` (alias `/plivo/answer-say`) →
    `<Response><Speak>…test message…</Speak></Response>`
- STT is confidence-gated only. **No hotwords / word-fix / fuzzy
  tricks were added** (Prateek's explicit instruction).

### Caddy on Azure (DONE, verified)
- Backup: `/etc/caddy/antseed.caddy.bak-plivo-20261129`.
- Added before the generic `/luffy-call/*` block:
  ```caddy
  # Plivo PSTN bridge (WSS + Answer URL): Plivo audio streaming -> Caddy -> tunnel -> this VM :8092.
  handle /luffy-call/plivo* {
      reverse_proxy 127.0.0.1:18092
  }
  ```
- The `*` matters: Caddy's `handle /luffy-call/plivo` matches only
  that exact path, so the first version routed the WS but NOT
  `/luffy-call/plivo/answer` (public POST returned 404 from the
  slow API). With the wildcard, both the WS and the Answer URLs
  reach the live server.
- Same fix applied to the Twilio block (`handle /luffy-call/twilio`
  → `/luffy-call/twilio*`), so public `/luffy-call/twilio/status`
  now works too. No tunnel change (same 18092 → 8092).
- `caddy validate` passed, `systemctl reload caddy` done, service
  `active`.
- Rollback: `sudo cp /etc/caddy/antseed.caddy.bak-plivo-20261129
  /etc/caddy/antseed.caddy && sudo systemctl reload caddy`.

## Verification done (2026-11-29, no dial)

| Check | Result |
|---|---|
| `py_compile` server.py + plivo_out.py | PASS |
| `plivo_out.py --account` | Account "Prateek Chintawar", $9.50, standard |
| `plivo_out.py --list-numbers` | 1 number, ends 13 (masked) |
| mulaw roundtrip (1 s 440 Hz sine) | corr 0.9999, RMS ratio 0.997; 20 ms frames 160 B mulaw |
| Live server restarted (new code) | `/health` ok, uptime fresh, `token_fp` unchanged |
| `GET /plivo/status` local + public | `{"plivo_route": true, "active_call": false, "allowlisted_calls": 0}` |
| `GET /twilio/status` public | now works too (Caddy wildcard fix) |
| Public `POST /luffy-call/plivo/answer` | 200, correct `<Stream>` XML (bidirectional, keepCallAlive, mulaw 8k, wss URL) |
| Public `GET /luffy-call/plivo/answer` | 200, same XML |
| Public `POST /luffy-call/plivo/answer-say` | 200, `<Speak>` test message |
| Plivo WS local, fake callId | closed 4401 on both `/luffy-call/plivo` and `/plivo` |
| Public Plivo WSS, fake callId | closed 4401 — Caddy → tunnel → server → auth gate, end to end |
| App WS local (reconnect test) | state listening → pong → end OK, health ok after |
| Public app WSS (`wss://…/luffy-call/live`) | state listening → pong → end OK (relay regression check) |
| No secrets in new/edited files | key-name literals only; no values anywhere; allowlist file does not exist yet (no call placed) |

## Still untested (needs Prateek's agreed test time)

1. Phase 1: `--call-phase1` at an agreed time. Success = phone
   rings, hears the spoken message. If `<Speak>` works, the
   number + Answer URL + Plivo trial all work.
2. Phase 2: `--call-phase2` only after Phase 1 passes. Success =
   live two-way talk over the real phone call, barge-in working.
   This is the one Twilio trial blocked — Plivo documents
   streaming on trial, but only the real call proves it.

## Honest note: what Plivo does and does NOT fix

- **Fixes ringing**: a real phone ring from Luffy's own US number.
  **Fixes interface**: the normal phone dialer — no app UI at all.
- **Does NOT fix hearing**: same faster-whisper tiny STT, same
  VAD, same confidence gating. PSTN audio is 8 kHz narrowband
  (worse than the app's 16 kHz mic), and PSTN has no app-side AEC,
  so Luffy's own voice may echo back and trip barge-in. If it
  false-fires, tune `TTS_IGNORE_MS` / `BARGE_MIN_SPEECH_MS` —
  do not add word lists.
- Turns will feel slow: relay RTT is already ~340–490 ms and the
  measured live-turn floor is ~2.9 s before any PSTN overhead.
