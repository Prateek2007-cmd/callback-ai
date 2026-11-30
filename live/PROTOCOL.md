# Luffy Call LIVE — wire protocol (v1)

Contract between the Android client (`LiveCallActivity`) and the live
voice server on this VM. This file is the authority; if the server and
this file disagree, the file wins and the server is wrong.

## 1. Transport and paths

| Item | Value |
|---|---|
| Public URL (phone) | `wss://prateek-antseed.duckdns.org/luffy-call/live` |
| What the server actually serves | WebSocket at path **`/`** (root) on `127.0.0.1:8092` |
| Why the paths differ | Caddy on Azure does `handle_path /luffy-call/live` — it strips the prefix before proxying, so the server sees `/`. The reverse tunnel forwards Azure `127.0.0.1:18092` → this VM `127.0.0.1:8092`. |
| Direct local URL (testing on this VM) | `ws://127.0.0.1:8092/` — `/live` is also accepted and behaves identically |
| Test client (browser) | `http://127.0.0.1:8092/test` |
| Health | `GET http://127.0.0.1:8092/health` → `{"ok": true, ...}` (no auth) |

One call at a time. A second connection while a call is active gets
`{"type":"error","error":"busy: another call is active"}` and is closed
(code 1013). Reconnect after the first call ends.

## 2. Auth

Same Bearer token as the slow API (`~/workspace/luffy-call/secret` on
this VM). **Never put the token in the URL.** Two ways, either works:

1. **Header (preferred for Android):**
   `Authorization: Bearer <token>` on the WebSocket handshake.
2. **First message (needed for browsers — JS WebSocket can't set headers):**
   `{"type": "auth", "token": "<token>"}` as the first text frame.

Audio frames sent before auth are dropped. A bad token gets
`{"type":"error","error":"bad token"}` and the socket is closed (4401).
The server never logs or echoes the token.

## 3. Audio format (both directions)

- **Encoding:** raw PCM, signed 16-bit little-endian, **16 kHz, mono**.
- **Client → server (mic):** binary frames, **20 ms = 640 bytes** each
  (320 samples). 10 ms / 40 ms frames are also accepted.
- **Server → client (Luffy's voice):** binary frames, PCM as above,
  in **~100 ms chunks (3200 bytes)**. Play them back-to-back with no
  gap; do not wait for a full sentence.
- **No codec in v1** (no Opus). PCM is ~256 kbps; fine on Wi-Fi/4G.
- **Mic must keep running while Luffy speaks** — that is what makes
  interruption possible. Use `AudioRecord` with source
  `VOICE_COMMUNICATION`, plus Android `AcousticEchoCanceler` +
  `NoiseSuppressor`, audio mode `MODE_IN_COMMUNICATION`, speakerphone on.

## 4. Messages (JSON text frames)

### 4.1 Client → server

| `type` | Fields | Meaning |
|---|---|---|
| `auth` | `token` | Authenticate (only if no Authorization header). First message. |
| `ping` | — | Keep-alive. Server replies `pong`. |
| `mute` | `muted: bool` | `true` = stop sending mic frames; server also stops listening. `false` = resume. Mute mutes the **mic**, not playback. |
| `text` | `text: string` | Typed fallback: treated as a finished user turn (goes through the same LLM → TTS path). Use when the mic is unavailable. |
| `end` | — | Hang up. Server writes the call summary, replies with `end`, closes. |

Binary frames are always mic audio (see §3). No other client message
types exist in v1.

### 4.2 Server → client

| `type` | Fields | Meaning |
|---|---|---|
| `state` | `state: "listening" \| "thinking" \| "speaking" \| "idle"`, `authed?: bool`, `needs_auth?: bool` | Call state. Show it in the UI. First message after connect is `listening` (+ `needs_auth: true` if no header auth yet). |
| `transcript` | `role: "user" \| "assistant"`, `text: string`, `final: bool` | A finished turn. `final` is always `true` in v1 (no partials). Show user lines and Luffy lines live on screen. |
| `stop_audio` | — | **Stop playback immediately**: flush the AudioTrack queue and discard all buffered TTS audio. Sent on barge-in. |
| `barge_in` | `truncated_at: string` | You interrupted Luffy. `truncated_at` is the last sentence he fully spoke — the saved transcript ends there. |
| `handoff` | `text: string`, `message_id: string \| null`, `error?: string` | Luffy took a long task: it was enqueued in the slow store (`message_id`) and the app will ring when done. `message_id: null` + `error` means the slow store was unreachable — Luffy still says so in the call. |
| `error` | `error: string` | Non-fatal problem (LLM failed, STT failed…). Show it; the call stays open. |
| `mute` | `muted: bool` | Echo of your mute state. |
| `pong` | — | Reply to `ping`. |
| `end` | `reason: string` | Call is ending (client asked, or disconnect). Stop audio, stop the foreground service. |

### 4.3 Example exchange

```
C → S  (header) Authorization: Bearer <token>
S → C  {"type":"state","state":"listening","authed":true}
C → S  [binary: 640 bytes mic PCM]  × N   (Prateek speaks)
S → C  {"type":"state","state":"thinking"}
S → C  {"type":"transcript","role":"user","text":"Hi Luffy, how is Eclipse going?","final":true}
S → C  {"type":"state","state":"speaking"}
S → C  [binary: 3200 bytes PCM] × N       (Luffy answers, sentence by sentence)
S → C  {"type":"transcript","role":"assistant","text":"It's going well — the brain rebuild is merged.","final":true}
S → C  {"type":"state","state":"listening"}
C → S  [binary mic PCM]  (Prateek talks over Luffy mid-sentence)
S → C  {"type":"stop_audio"}
S → C  {"type":"barge_in","truncated_at":"It's going well."}
S → C  {"type":"state","state":"listening"}
C → S  {"type":"end"}
S → C  {"type":"end","reason":"client ended"}
```

## 5. Barge-in (interruption) rules

- Server-side VAD watches the mic **even while TTS is playing**.
- Speech counts only after 250 ms continuous (350 ms while Luffy is
  speaking), confidence ≥ 0.5, and VAD is ignored for ~100 ms after TTS
  starts (echo guard). Android AEC is the main echo defence.
- On barge-in the server: kills TTS at once, aborts the LLM stream,
  sends `stop_audio` + `barge_in`, truncates the saved assistant turn
  at the last fully-spoken sentence, and goes back to `listening`.
  The client must stop AudioTrack **on `stop_audio`**, not on `barge_in`
  (the two arrive together; `stop_audio` is the one that means "silence now").
- Target: Luffy's voice stops < 300 ms after Prateek starts speaking.
- Backchannels ("hmm", "yeah") may occasionally count as interruptions.
  That is expected on every voice agent; the 250/350 ms bar is the tuning
  knob. Do not add client-side VAD — the server is the only judge.

## 6. Behaviour the client can rely on

- Replies are **1–2 short sentences, simple English**. Long work is
  never done live: Luffy says "I'll do it and ring you when it's done"
  and the server enqueues it (`handoff` message).
- The server knows Prateek's projects from its cards (Eclipse, tbpp,
  AERIS-TWIN, Text Statistics Counter, Dusk Run, …) — no tool call
  needed for "how is Eclipse going?".
- **Audio is never recorded or stored.** Only text (transcript +
  3-line summary) is saved to the slow store at call end, marked
  `[live-call]`. Show "this call is not recorded — only notes are saved"
  in the call UI.
- If the LLM or TTS fails mid-turn, the server sends `error` and Luffy
  says "Sorry, I lost the thread there. Say that again?" — the call
  stays open.
- If the socket drops, show "connection lost, tap to reconnect".
  Reconnect = new WebSocket, new call, fresh context (no resume).

## 7. What the client must NOT do

- Do not send Opus, WAV headers, or any framing around PCM — raw
  little-endian int16 only.
- Do not stop the mic while Luffy speaks (breaks barge-in).
- Do not put the token in the URL, logs, or crash reports.
- Do not run VAD, STT, or LLM on the phone — all of it is server-side.
- Do not expect partial transcripts, tool results, or images/links
  mid-call in v1.
