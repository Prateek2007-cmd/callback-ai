# CallbackAI — your AI calls you back, for free

Your personal AI gets a phone identity and **rings you first**. You talk,
it talks back, live. No paid number, no card, no KYC, no per-minute charge.
Calls run over Wi-Fi / mobile data.

> **Honest status:** this works live — real two-way calls have passed — but
> it is a personal setup, not a polished product. The hearing (STT) still
> garbles short phrases sometimes, and the tunnels it depends on need the
> auto-recovery in `linphone/recover-after-replacement.sh`. See
> [Known limits](#known-limits).

## How it works

```
You (Linphone app) ⇄ Linphone SIP ⇄ Pipecat bot on a small VM ⇄ free LLM
                                        ├─ faster-whisper STT (local)
                                        ├─ DeepSeek v4.1 Flash (free routes)
                                        └─ Edge TTS, Aria voice (free)
```

1. **Linphone bot** (`linphone/`) — a Pipecat SIP bot that registers as
   your AI's Linphone username. It can **dial you** (outbound, UDP) and
   **answer when you call it** (inbound, TLS). Opus first, G.711 fallback.
2. **Live voice server** (`live/`) — the same brain over WebSocket for the
   Luffy Call web app, plus optional Twilio / Plivo PSTN call-outs
   (trial limits apply — see `live/TWILIO.md` and `live/PLIVO.md`).
3. **The bridge** — the call brain and the chat brain share one memory
   (`shared_memory.md`) and one task queue (`task_queue.jsonl`):
   - Say *"call me in one minute"* in a call → it rings you back.
   - Say *"ask Luffy to make a 3D website"* → the task lands in the queue
     for the chat agent, which builds it and rings you back with the result.
   - Say *"remind me at 8:30 about the calculator"* → reminder call.
   - Proactive caring calls (good morning, evening check-in) inside a
     hard 08:00–24:00 window — off by default, you pick the times.
   - If every LLM route is down, the bot says so in-call, queues your
     words, and never pretends it did the work.

## Quick start

1. Create two free Linphone accounts at
   [linphone.org](https://www.linphone.org) — one for the bot, one for you.
   No card, no KYC.
2. Copy `linphone/config.example.env` to `linphone.env` (0600) and fill in
   the two usernames, the bot's password, and your LLM key.
   **You do not need Muse.** Set `OPENAI_API_KEY` +
   `OPENAI_BASE_URL` + `OPENAI_MODEL` in `llm-keys.env` (any
   OpenAI-compatible endpoint — Groq, OpenAI, Together) and the bot
   uses that as its brain. The FreePi / DeepAI routes in the chain are
   the author's own gateways; they will not work for you.
3. On a small Linux VM with a public IP:
   `pip install -r linphone/requirements.txt`, then
   `./linphone/run-listen.sh` (registers and waits for calls).
4. Dial the bot from the Linphone app, or run `./linphone/dial.sh` to have
   the bot ring you. Outbound dials must use UDP
   (`SIP_TRANSPORT=udp`) — baresip cannot ACK through Linphone's `sips:`
   TLS route (see `linphone/README.md` for the full story).
5. `linphone/sip_bot.py --check` runs the full self-test (STT, TTS, LLM
   chain, prompt) without placing a call.

## Why this exists

Every "give your AI a phone number" service we checked costs money or
needs business KYC for an Indian number: Twilio trial blocks `<Stream>`,
Plivo trial bars calls to India, Voicelink needs PAN + Aadhaar and
₹299/month. Linphone + Pipecat is the free path that actually rang a
phone — app-to-app, not a +91 number. The PSTN adapters in `live/` are
kept for when a paid number is worth it.

## Known limits

- App-to-app only. No +91 number, no PSTN dial-in, no call forwarding
  from a real mobile (that needs a paid DID bridge).
- Tiny STT is fast (~3 s/turn) but drops words on short phrases;
  Whisper small is accurate but slow (~6–12 s/turn). One config line
  switches between them.
- The bot's brain reaches the LLM through SSH tunnels from another VM;
  if that VM is replaced, `recover-after-replacement.sh` (run every
  5 minutes by cron) restores the timers and tunnels.
- No live push guarantee when the Linphone app is killed.

## Layout

- `linphone/` — SIP bot, bridge (memory / queue / call-backs /
  proactive calls), LLM fallback chain, watchdogs, systemd units.
- `live/` — WebSocket live-voice server + Twilio / Plivo call-out tools.

## License

MIT. Pipecat, faster-whisper, Linphone and Edge TTS keep their own
licenses.
