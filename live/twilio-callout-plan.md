# Twilio PSTN call-out — build plan (written 2026-11-29, before keys arrive)

Goal: Luffy places a real phone call to Prateek's mobile and talks live,
not just through the app. Trial-first, then stack Plivo + Exotel.

## Where things stand

- Prateek is signing up at twilio.com/try-twilio (free, no card) and will
  paste Account SID + Auth Token in chat. Vault API flow DECLINED it:
  Twilio auth is a username+password pair, not a single API key.
- Keys go ONLY in `~/workspace/orchestrator/gateway-credentials` (0600),
  as TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN. Never in memory, code,
  logs, or any other file. Same rule as HMS / FREEINFERENCE keys.
- Destination is his signup number (auto-verified on trial). Fetch it
  from the API (`OutgoingCallerIds`) — do not ask him for it again.

## Verified trial facts (Twilio docs, checked 2026-11-29)

- 75 voice minutes total (docs) — signup page still says $15 credit,
  which at $0.0496/min to India would be ~300 min. Count on 75.
- Trial expires after 30 days. 10-minute cap per call.
- Trial calls play a robot message first: he must press any key to
  connect. Calls only to verified numbers (his is auto-verified).
- One trial number per account (a US number). Org max 2 parent accounts
  with trial entitlements; one number verifiable on max 3 accounts.
- Calls restricted to signup country (India, from his number) — good.
- Some TwiML verbs are blocked on trial. `<Say>` is fine. `<Stream>` is
  UNVERIFIED on trial — Phase 2 test decides. If blocked, live bridge
  needs an upgraded account; Phase 1 (spoken message) still works.

## Architecture (measured, not guessed)

Live server: FastAPI on this VM 127.0.0.1:8092, WS at `/`, pipeline
PCM 16 kHz mono in -> Silero VAD -> faster-whisper tiny -> DeepSeek
v4.1 via FreePi -> TTS CLI --stream -> ffmpeg -> PCM 16 kHz mono out.
One call at a time (`active_call` slot). Auth: Bearer token from
`~/workspace/luffy-call/secret`.

Public path: phone -> `wss://prateek-antseed.duckdns.org/luffy-call/live`
-> Azure Caddy `handle_path /luffy-call/live` (strips prefix, server
sees `/`) -> reverse SSH tunnel Azure 18092 -> VM 8092. Tunnel +
watchdog already running (cron, every minute). Azure is a dumb relay.

## Phase 1 — test call that speaks (first, proves keys + number + trial)

- Module `twilio_out.py` in `~/workspace/luffy-call/live/` (stdlib +
  `requests`, which honours proxy env; aiohttp would need trust_env).
- `POST https://api.twilio.com/2010-04-01/Accounts/{SID}/Calls.json`,
  HTTP Basic (SID, token). Fields: `To` (his +91, from
  OutgoingCallerIds), `From` (trial number, from IncomingPhoneNumbers),
  `Url` = TwiML Bin URL.
- TwiML Bin (Twilio-hosted static TwiML, no server needed):
  `<Response><Say voice="alice">Hey Prateek, it's Luffy...</Say></Response>`.
- Success = phone rings, he presses a key, hears the message.
  Then Phase 2.

## Phase 2 — live two-way bridge (the real thing)

- New WS route in `server.py`: `@app.websocket("/luffy-call/twilio")`.
  Twilio Media Streams protocol: JSON events `connected` / `start`
  (streamSid, callSid) / `media` (base64 mulaw 8 kHz) / `dtmf` /
  `stop`. Outbound: `{"event":"media","streamSid":...,"media":
  {"payload": base64 mulaw}}`.
- Audio conversion: mulaw 8 kHz <-> PCM 16 kHz mono. Use `audioop`
  (present in the 3.12 venv: `ulaw2lin`, `lin2ulaw`, `ratecv`) with a
  numpy fallback. Inbound mulaw -> PCM 16k -> `session.audio_q`;
  outbound TTS PCM 16k -> 8k -> mulaw -> media messages. Reuse the
  whole CallSession pipeline (VAD/STT/LLM/TTS/barge-in) via a small
  adapter: `send_bytes` = resample+mulaw+send media; `send_text` =
  drop/translate control messages (no app UI on a phone call).
- Auth: Twilio can't send our Bearer token. Gate by CallSid
  allowlist: when we place a call, record its CallSid; the WS handler
  only accepts a `start` event whose callSid is in the recent (10-min)
  allowlist, else close. Reuses the `active_call` slot so an app call
  and a PSTN call can never overlap.
- Caddy change on Azure (one route, same pattern as `/live`):
  `handle /luffy-call/twilio { reverse_proxy 127.0.0.1:18092 }` —
  `handle`, NOT `handle_path`, so the path is preserved and the server
  sees `/luffy-call/twilio` (distinct from the app's `/`). Backup
  `/etc/caddy/antseed.caddy` first, `caddy validate`, `systemctl reload
  caddy`. No tunnel change: same 18092 -> 8092 forward.
- TwiML Bin for Phase 2: `<Response><Stream
  url="wss://prateek-antseed.duckdns.org/luffy-call/twilio"/></Response>`.
- Watch-outs: PSTN has no app-side AEC, so Luffy's own voice may echo
  back and trip barge-in — tune TTS_IGNORE_MS / BARGE_MIN_SPEECH_MS
  if it false-fires. Relay RTT is already ~340–490 ms, so turns will
  feel slower than the app. Trial 10-min cap ends the call mid-talk;
  say so at the start of the call.
- If `<Stream>` is blocked on trial: fall back to `<Say>` + `<Gather>`
  (speak a message, take a keypad reply) and tell Prateek plainly the
  live bridge needs a paid upgrade. Do NOT fake it.

## Phase 3 — stack the other trials (after Twilio works)

- Plivo: $10 / ~₹1,000 credit, India calls ₹0.38/min, number ₹200/mo.
  Audio streaming (WebSocket) documented — same bridge shape, new
  endpoint. Needs KYC docs for India numbers. No expiry claimed.
- Exotel: 7-day trial, ₹500–1,000 credits. Use FIRST once built (it
  dies fastest). Live two-way streaming support UNVERIFIED — check
  before promising a live call; otherwise TTS-message calls only.
- Order of use (expiry): Exotel (7d) -> Twilio (30d) -> Plivo (no
  expiry). At 10 min/day one account lasts ~2–4 months realistic;
  3–4 accounts ~4–12 months realistic (Twilio caps at 2 trial
  accounts/org; Plivo KYC likely blocks repeats). Luffy Call app
  stays free forever — the PSTN path is a complement, not a
  replacement. After trials, Plivo paid ≈ ₹250–300/mo for 5–10
  min/day.

## Do-not list

- Never paste/print SID, token, or the call token anywhere except the
  0600 credentials file. Never put the token in a URL (incl. Stream URL).
- Never claim a call worked without a real answered test. Phase 1
  first, Phase 2 only after Phase 1 passes.
- Never auto-dial anything except Prateek's verified number, and only
  when he asked for a call.
