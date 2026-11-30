# CallbackAI

**No minute cap. No per-minute billing. Talk as long as you want.**

Talk to an AI in Linphone and ask it to call you back at a time you choose.

## Why it's different

Most phone AI charges you by the minute, needs a paid Twilio number, a card,
and an account. CallbackAI needs none of that.

- **Unlimited talk time — no minute cap.** There is no 10-minutes-a-month
  free tier and no per-minute charge anywhere in the code. The only real
  limits are your free LLM provider's daily quota and your VM.
- **It calls you back.** Say "call me in one minute" and it rings you. Say
  "ask Luffy to make a 3D website" and it works on it, then rings you when
  it's done. Other phone bots only answer — they never call you first.
- **It remembers you.** Shared memory across calls, so it knows what you
  asked last time and what it promised to do.
- **It calls you on its own, too.** Good-morning, afternoon and evening
  check-in calls at times you pick — the bot starts the call, not you.
- **No card, no KYC, no paid number.** Two free Linphone accounts and a free
  LLM route (Groq free tier works). No Twilio, no Retell, no Vapi bill.
- **Self-hosted, yours.** Runs on your own VM. No minute counter on someone
  else's server, no account that can be shut off.

The thing that matters most is the callback: the bot doesn't just answer
your call, it rings you back when the work is done. That is what no other
free option does.

| | CallbackAI | Paid phone AI (Retell / Vapi / Bolna) | agentring hosted free |
| --- | --- | --- | --- |
| Minute cap | **None** | Per-minute billing | 10 min / month |
| Phone number | Free Linphone account | Paid Twilio number | App + account |
| Card / KYC | None | Card needed | Account needed |
| Calls you back | Yes, timed + when work is done | No | No |
| Memory across calls | Yes | Varies | No |
| Proactive check-in calls | Yes | No | No |

## What it does

- Answers calls from your configured Linphone account with a spoken greeting.
- Transcribes speech on the host with faster-whisper, sends the text to an
  OpenAI-compatible model, and speaks the response with Edge TTS or local Piper.
- Queues requests like “Call me in one minute” and dials once when the request
  is due. The listener resumes after the callback.
- Renews the listener's SIP registration about every three minutes and logs
  registrar confirmation or a retry.
- Can save notes and hand-offs in local files. An external worker or a human
  can pick those up.

## What you can and cannot do

The quickstart is **Linphone-to-Linphone over the internet**. It has no real
+91 number, PSTN dial-in, or forwarding from a mobile number. The separate
WebSocket server includes experimental telephony adapters with provider
restrictions. The bot can queue work, and completing that work takes an
external worker.

Free LLM routes can change, hit limits, or go offline. You supply your own
endpoint, key, and model for the demo. Short or noisy speech can need a
repeat. Callbacks depend on the phone being reachable, and Linphone push
delivery can vary when the app is closed.

## First callback in five commands

Have a **Linux host with systemd, sudo, FFmpeg, and Python 3.12 or newer** ready.
The host needs SIP connectivity including UDP for the callback, access to
the package index and the initial Whisper model download, and a working
TTS route. Use a checkout path without spaces for the demo service. Aim for
15 minutes once the host, accounts and endpoint are ready. First downloads
and provider delays can take longer.

### Get a free VM

- **Oracle Cloud Always Free** (best on paper): Ampere ARM, historically
  4 OCPU / 24 GB RAM free forever (new accounts may get 2 OCPU / 12 GB).
  Catch: sign-up needs a card for verification only (~₹100 / $1 hold,
  reverses). RuPay cards fail; Visa/Mastercard credit works best. Free
  capacity is often unavailable — you may have to retry for days.
- **Azure for Students** (what this bot actually runs on): $100 credit,
  no card at sign-up with a student email. The VM here is
  `Standard_B2ls_v2` (2 vCPU, 4 GB RAM). Note: the free B2ats_v2 hours
  bucket does NOT cover B2ls_v2, so it draws on the student credit
  (~$42/month list price). The smaller B2ats_v2 (1 GB RAM) is free but
  too small — the bot alone needs ~300 MB and the STT model load is very
  slow on it.

### Get a free LLM

You do not need Muse. Any ONE of these gives the bot a brain:

- **Groq (recommended for strangers):** free tier, sign up at groq.com,
  create an API key, set `OPENAI_BASE_URL=
  https://api.groq.com/openai/v1` and `OPENAI_MODEL=
  llama-3.3-70b-versatile`. Fast and free within limits.
- **OpenAI / Together / any OpenAI-compatible endpoint:** same three
  settings, your key, your URL, your model.
- **How the author got his free DeepSeek (optional, advanced):** the
  chain in `linphone/llm_chain.py` also tries FreePi (free tier via
  GitHub device flow, deepseek-v4.1-flash), DeepAI Code (free via Google
  sign-in), 100milionseek (free key, 100M tokens/day) and FreeInference
  (free key, Harvard research service). These are unofficial relays —
  they can break, change limits, or disappear, and you must never send
  secrets through them. They are NOT needed to run the bot; the Groq
  route above is enough.

Create two Linphone accounts, one for the bot and one for you. Sign into
the phone app with **your** account. Have an OpenAI-compatible chat
completions API key, base URL including its version path, and model ID
from your provider ready.

```bash
git clone https://github.com/Prateek2007-cmd/callback-ai.git
cd callback-ai
./setup.sh --init
nano linphone/linphone.env linphone/llm-keys.env
./setup.sh --demo
```

In the editor, fill in `LUFFY_SIP_USER` and `LUFFY_SIP_PASSWORD` for the bot,
and `PRATEEK_SIP_USER` for the phone account. Use bare usernames. In
`llm-keys.env`, fill `OPENAI_API_KEY`, `OPENAI_BASE_URL` and `OPENAI_MODEL`.
Use plain `KEY=value` lines without quotes. Both files are local and ignored
by Git. The demo runs the existing listener as a temporary systemd service
and checks for callbacks every 60 seconds in this terminal. Leave it open.

1. Wait for `Registered on Linphone as … — waiting for calls` in
   `linphone/service.log`. In the phone app, call
   `sip:<bot-username>@sip.linphone.org`. Wait for the greeting.
2. Say **“Call me in one minute.”** Wait for the reply, then hang up.
3. Keep Linphone open. Answer the callback in about one to two minutes
   after the request, allowing for watcher polling and dial warm-up.
   Expect a greeting saying you asked the bot to ring you. Hang up from
   the phone.
4. In `linphone/task_queue.jsonl`, the callback should move from
   `queued` to `done`. The corresponding `linphone/callback-*.log`
   should show `Outbound call answered` and
   `Call ended (participant left)`. The listener should register again in
   `linphone/service.log`. Press Ctrl-C in the demo terminal to stop it.

## Troubleshooting

| Symptom | Check |
|---|---|
| Setup names missing fields | Fill those fields in the env file it names and rerun setup. |
| Speech model fails to load | Allow the first model download or point `WHISPER_MODEL` to a local model. |
| All LLM routes are down | Verify the key, base URL and model. The listener can still register and give its existing model-outage response. |
| Linphone login fails | Check the bot credentials and SIP connectivity from the host. |
| The phone never rings back | Check the queue for a `queued` callback and read the watcher terminal and per-callback log. Keep the phone account online and check UDP from the host. |

## Repository map

- [`linphone/`](linphone/) contains the SIP bot, speech services, task queue,
  callback watcher, and deployment units. Run `./setup.sh` for setup alone.
  See the [Linphone operations reference](docs/linphone-operations.md) for
  persistent services and the hearing, hang-up and four-hour idle tests.
- [`live/`](live/) contains the optional [WebSocket voice server](live/OVERVIEW.md)
  and the experimental phone adapters.
- Local regression tests live in [`linphone/tests/`](linphone/tests/).
  Run `linphone/venv/bin/python -m unittest discover -s linphone/tests -v`.
  Some legacy tests need provider access, local model caches or deployment
  fixtures.
