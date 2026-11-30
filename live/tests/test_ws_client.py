#!/usr/bin/env python3
"""End-to-end WS test for the live server (Step 5).

Usage: test_ws_client.py <mode> [clip]
  mode=turn     send one clip in real time, measure last-frame -> first-audio
  mode=barge    start a turn, then talk over the reply, measure stop_audio time
  mode=reconnect connect/disconnect twice, server must stay up
  mode=handoff  send a long-task clip (uses text message for determinism)
Token is read from ~/workspace/luffy-call/secret, never printed.
"""
import asyncio, json, sys, time, wave, pathlib
import websockets

BASE = pathlib.Path(__file__).resolve().parent
TOKEN = (pathlib.Path.home() / "workspace" / "luffy-call" / "secret").read_text().strip()
URL = "ws://127.0.0.1:8092/"

def load_pcm(path):
    with wave.open(str(path)) as w:
        return w.readframes(w.getnframes())

async def recv_loop(ws, events, stop):
    while not stop.is_set():
        try:
            msg = await asyncio.wait_for(ws.recv(), timeout=0.5)
        except asyncio.TimeoutError:
            continue
        except Exception:
            break
        if isinstance(msg, bytes):
            events.append(("audio", time.time(), len(msg)))
        else:
            d = json.loads(msg)
            events.append(("msg", time.time(), d))

async def send_clip_realtime(ws, clip, events):
    pcm = load_pcm(clip)
    frame = 640  # 20 ms
    t_last = None
    for i in range(0, len(pcm), frame):
        await ws.send(pcm[i:i + frame])
        t_last = time.time()
        await asyncio.sleep(0.02)
    return t_last

async def turn_test(clip):
    events, stop = [], asyncio.Event()
    async with websockets.connect(URL, additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        recv = asyncio.create_task(recv_loop(ws, events, stop))
        await asyncio.sleep(0.5)
        t_last = await send_clip_realtime(ws, clip, events)
        # wait for first audio + transcript + back to listening (max 25 s)
        t_end = time.time() + 25
        first_audio = None
        while time.time() < t_end:
            for kind, t, v in events:
                if kind == "audio" and first_audio is None:
                    first_audio = t
            states = [v for k, _, v in events if k == "msg" and v.get("type") == "state"]
            if first_audio and states and states[-1].get("state") == "listening" and len(states) >= 3:
                break
            await asyncio.sleep(0.2)
        stop.set(); await recv
        print(f"last mic frame sent: {t_last:.2f}")
        for kind, t, v in events:
            if kind == "msg":
                print(f"  +{t - t_last:6.2f}s {v}")
            elif kind == "audio" and first_audio == t:
                print(f"  +{t - t_last:6.2f}s FIRST AUDIO ({v} bytes)")
        n_audio = sum(1 for k, _, _ in events if k == "audio")
        total_pcm = sum(v for k, _, v in events if k == "audio")
        print(f"audio frames: {n_audio}, total PCM: {total_pcm} bytes ({total_pcm/32000:.1f}s)")
        if first_audio:
            print(f"TURN LATENCY last-frame -> first audio: {first_audio - t_last:.2f}s (target <2.5s)")
        # hang up cleanly
        try:
            await ws.send(json.dumps({"type": "end"}))
            await asyncio.sleep(1)
        except Exception:
            pass

async def barge_test(clip_q, clip_interrupt):
    events, stop = [], asyncio.Event()
    async with websockets.connect(URL, additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        recv = asyncio.create_task(recv_loop(ws, events, stop))
        await asyncio.sleep(0.5)
        t_last = await send_clip_realtime(ws, clip_q, events)
        # wait until speaking + some audio received
        t_end = time.time() + 20
        speaking_at = None
        while time.time() < t_end:
            aud = [t for k, t, _ in events if k == "audio"]
            if aud:
                speaking_at = aud[0]
                break
            await asyncio.sleep(0.1)
        if speaking_at is None:
            print("BARGE TEST FAILED: no TTS audio arrived"); return
        print(f"TTS audio started +{speaking_at - t_last:.2f}s after mic end; "
              f"interrupting now with {clip_interrupt.name}...")
        await asyncio.sleep(1.0)  # let a sentence play
        t_barge = time.time()
        await send_clip_realtime(ws, clip_interrupt, events)
        t_end = time.time() + 10
        stop_audio_at = None
        while time.time() < t_end:
            for k, t, v in events:
                if k == "msg" and v.get("type") == "stop_audio" and stop_audio_at is None:
                    stop_audio_at = t
            if stop_audio_at:
                break
            await asyncio.sleep(0.05)
        stop.set(); await recv
        if stop_audio_at:
            print(f"BARGE-IN stop_audio arrived {(stop_audio_at - t_barge)*1000:.0f}ms after "
                  f"interrupt audio started (target <300ms from speech onset; "
                  f"VAD needs ~350ms of speech, so this includes detection)")
        else:
            print("BARGE TEST FAILED: no stop_audio received")
            for k, t, v in events:
                print(f"  {k} +{t - t_barge:.2f}s {v if k == 'msg' else str(v)+' bytes'}")
        try:
            await ws.send(json.dumps({"type": "end"})); await asyncio.sleep(1)
        except Exception:
            pass

async def reconnect_test():
    import urllib.request
    for i in (1, 2):
        async with websockets.connect(URL, additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            await ws.send(json.dumps({"type": "ping"}))
            msg = await asyncio.wait_for(ws.recv(), timeout=5)
            print(f"  conn {i}: {msg}")
            await ws.send(json.dumps({"type": "end"}))
            await asyncio.sleep(0.5)
    h = urllib.request.urlopen("http://127.0.0.1:8092/health", timeout=5)
    print("  health after reconnects:", h.read().decode()[:120])

async def handoff_test():
    events, stop = [], asyncio.Event()
    async with websockets.connect(URL, additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        recv = asyncio.create_task(recv_loop(ws, events, stop))
        await asyncio.sleep(0.5)
        await ws.send(json.dumps({"type": "text",
                                  "text": "Can you build me a report on the weather in Hyderabad for tomorrow?"}))
        await asyncio.sleep(12)
        stop.set(); await recv
        for k, t, v in events:
            print(f"  {k} {v if k == 'msg' else str(v)+' bytes'}")
        try:
            await ws.send(json.dumps({"type": "end"})); await asyncio.sleep(1)
        except Exception:
            pass

if __name__ == "__main__":
    mode = sys.argv[1]
    clips = BASE / "clips"
    if mode == "turn":
        asyncio.run(turn_test(clips / "clip1.wav"))
    elif mode == "barge":
        # long question -> multi-sentence reply; interrupt with clip2
        asyncio.run(barge_test(clips / "clip2.wav", clips / "clip1.wav"))
    elif mode == "reconnect":
        asyncio.run(reconnect_test())
    elif mode == "handoff":
        asyncio.run(handoff_test())
