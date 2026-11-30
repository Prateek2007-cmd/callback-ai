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

### 1. Get a free VM

The bot needs a small Linux VM with a public IP (SIP cannot run behind
a sandbox egress proxy — UDP is blocked there). Two free paths:

- **Oracle Cloud Always Free** (best on paper): Ampere ARM, historically
  4 OCPU / 24 GB RAM free forever (new accounts may get 2 OCPU / 12 GB).
  Catch: sign-up needs a card for verification only (~₹100 / $1 hold,
  reverses). RuPay cards fail; Visa/Mastercard credit works best.
  Free capacity is often unavailable — you may have to retry for days.
- **Azure for Students** (what this bot actually runs on): $100 credit,
  no card at sign-up with a student email. The VM here is
  `Standard_B2ls_v2` (2 vCPU, 4 GB RAM) in East Asia. Note: the free
  B2ats_v2 hours bucket does NOT cover B2ls_v2, so it draws on the
  student credit (~$42/month list price). The smaller B2ats_v2 (1 GB
  RAM) is free but too small — the bot alone needs ~300 MB and the
  STT model load is very slow on it.

Either works. Pick Oracle if you have a card, Azure Students if you
have a student email and no card.

### 2. Get a free LLM (the brain)

You do not need Muse. Any ONE of these gives the bot a brain:

- **Groq (recommended for strangers):** free tier, sign up at
  groq.com, create an API key, set `OPENAI_BASE_URL=
  https://api.groq.com/openai/v1` and `OPENAI_MODEL=
  llama-3.3-70b-versatile`. Fast and free within limits.
- **OpenAI / Together / any OpenAI-compatible endpoint:** same three
  settings, your key, your URL, your model.
- **How the author got his free DeepSeek (optional, advanced):** the
  chain in `linphone/llm_chain.py` also tries FreePi (free tier via
  GitHub device flow, deepseek-v4.1-flash), DeepAI Code (free via
  Google sign-in), 100milionseek (free key, 100M tokens/day) and
  FreeInference (free key, Harvard research service). These are
  unofficial relays — they can break, change limits, or disappear,
  and you must never send secrets through them. They are NOT needed
  to run the bot; the Groq route above is enough.

### 3. Deploy the bot

```bash
git clone https://github.com/Prateek2007-cmd/callback-ai.git
cd callback-ai/linphone
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp config.example.env linphone.env   # 0600 — never commit this file
# fill in: LUFFY_SIP_USER, LUFFY_SIP_PASSWORD, PRATEEK_SIP_USER
# plus OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL in llm-keys.env
./run-listen.sh                      # registers and waits for calls
```

Keep it running 24/7 with the systemd unit in this folder:

```bash
sudo cp luffy-linphone.service /etc/systemd/system/
sudo systemctl enable --now luffy-linphone
```

`sip_bot.py --check` runs the full self-test (STT, TTS, LLM chain,
prompt) without placing a call — run it first.

### 4. Connect and call

1. Create two free Linphone accounts at
   [linphone.org](https://www.linphone.org) — one for the bot, one for
   you. No card, no KYC. The bot's username goes in `LUFFY_SIP_USER`,
   yours in `PRATEEK_SIP_USER`.
2. On your phone, install Linphone, log in as your account, and call
   the bot's SIP address (`sip:<bot-username>@sip.linphone.org`). The
   bot greets first. Or have the bot ring you: `./dial.sh` (outbound
   dials must use UDP — `SIP_TRANSPORT=udp` — because baresip cannot
   ACK through Linphone's `sips:` TLS route; see `linphone/README.md`).
3. In a call, try: *"call me in one minute"* (it rings you back),
   *"remind me at 8:30 about the calculator"* (reminder call),
   *"ask Luffy to make a 3D website"* (lands in `task_queue.jsonl`
   for whatever agent you run on the other side).

For the paused-sentence hearing check, see the [Linphone phone test](linphone/README.md#hearing-test-on-your-phone).

### 5. The live web app (optional)

`live/` is the same brain over WebSocket for the Luffy Call web app,
plus optional Twilio / Plivo PSTN call-outs (trial limits apply —
Twilio trial blocks `<Stream>`, Plivo trial bars calls to India;
see `live/TWILIO.md` and `live/PLIVO.md`). You do not need it for
Linphone calls.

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
