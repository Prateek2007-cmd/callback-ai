#!/usr/bin/env python3
"""v2.2 WS tests: text turn (fast tools), audio callback turn, latency.

Usage: test_v22.py text "<message>" | audio <clip.wav> | turn <clip.wav>
Token from ~/workspace/luffy-call/secret, never printed.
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
            events.append(("msg", time.time(), json.loads(msg)))

async def text_turn(text, wait=20):
    events, stop = [], asyncio.Event()
    async with websockets.connect(URL, additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        recv = asyncio.create_task(recv_loop(ws, events, stop))
        await asyncio.sleep(0.5)
        t0 = time.time()
        await ws.send(json.dumps({"type": "text", "text": text}))
        t_end = time.time() + wait
        first_audio = None
        while time.time() < t_end:
            for k, t, v in events:
                if k == "audio" and first_audio is None:
                    first_audio = t
            states = [v for k, _, v in events if k == "msg" and v.get("type") == "state"]
            if first_audio and states and states[-1].get("state") == "listening" and len(states) >= 3:
                break
            await asyncio.sleep(0.2)
        stop.set(); await recv
        for k, t, v in events:
            if k == "msg":
                print(f"  +{t - t0:6.2f}s {v}")
            elif k == "audio" and first_audio == t:
                print(f"  +{t - t0:6.2f}s FIRST AUDIO ({v} bytes)")
        n_audio = sum(1 for k, _, _ in events if k == "audio")
        total_pcm = sum(v for k, _, v in events if k == "audio")
        print(f"audio frames: {n_audio}, total PCM: {total_pcm/32000:.1f}s")
        if first_audio:
            print(f"TURN LATENCY text-sent -> first audio: {first_audio - t0:.2f}s")
        try:
            await ws.send(json.dumps({"type": "end"})); await asyncio.sleep(1)
        except Exception:
            pass

async def audio_turn(clip, wait=25):
    events, stop = [], asyncio.Event()
    async with websockets.connect(URL, additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        recv = asyncio.create_task(recv_loop(ws, events, stop))
        await asyncio.sleep(0.5)
        pcm = load_pcm(clip)
        t_last = None
        for i in range(0, len(pcm), 640):
            await ws.send(pcm[i:i + 640])
            t_last = time.time()
            await asyncio.sleep(0.02)
        t_end = time.time() + wait
        first_audio = None
        while time.time() < t_end:
            for k, t, v in events:
                if k == "audio" and first_audio is None:
                    first_audio = t
            states = [v for k, _, v in events if k == "msg" and v.get("type") == "state"]
            if first_audio and states and states[-1].get("state") == "listening" and len(states) >= 3:
                break
            await asyncio.sleep(0.2)
        stop.set(); await recv
        for k, t, v in events:
            if k == "msg":
                print(f"  +{t - t_last:6.2f}s {v}")
            elif k == "audio" and first_audio == t:
                print(f"  +{t - t_last:6.2f}s FIRST AUDIO ({v} bytes)")
        n_audio = sum(1 for k, _, _ in events if k == "audio")
        total_pcm = sum(v for k, _, v in events if k == "audio")
        print(f"audio frames: {n_audio}, total PCM: {total_pcm/32000:.1f}s")
        if first_audio:
            print(f"TURN LATENCY last-frame -> first audio: {first_audio - t_last:.2f}s")
        try:
            await ws.send(json.dumps({"type": "end"})); await asyncio.sleep(1)
        except Exception:
            pass

if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "text":
        asyncio.run(text_turn(sys.argv[2]))
    elif mode == "audio":
        asyncio.run(audio_turn(pathlib.Path(sys.argv[2])))
    elif mode == "turn":
        asyncio.run(audio_turn(pathlib.Path(sys.argv[2])))
