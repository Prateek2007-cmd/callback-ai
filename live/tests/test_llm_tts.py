#!/usr/bin/env python3
"""Step 4: text -> FreePi v4.1 streaming -> sentence-chunked TTS -> PCM.
Measures TTFT, time to first sentence, time to first PCM audio byte."""
import asyncio, json, subprocess, sys, time
import aiohttp

FREEPI = "http://127.0.0.1:8452/v1/chat/completions"
SYSTEM = ("You are Luffy, Prateek's voice assistant. Reply in 1-2 short "
          "sentences, simple English, plain words.")
USER = "Say hi to Prateek and tell him one thing about the Eclipse project in one short sentence."

async def llm_stream():
    t0 = time.time()
    first_token = None
    full = ""
    async with aiohttp.ClientSession() as s:
        async with s.post(FREEPI, json={
            "model": "deepseek-v4.1-flash", "stream": True,
            "max_tokens": 120, "temperature": 0.7,
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": USER}],
        }, timeout=aiohttp.ClientTimeout(total=30)) as r:
            assert r.status == 200, f"LLM HTTP {r.status}"
            async for raw in r.content:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    d = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = d.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                tok = delta.get("content") or ""
                if tok and first_token is None:
                    first_token = time.time() - t0
                full += tok
                if "." in full or "!" in full or "?" in full:
                    break  # stop at first sentence for the TTS timing test
    return first_token, full, time.time() - t0

def tts_to_pcm(text):
    """Run tts --stream piped through ffmpeg; return (first_byte_s, total_s, pcm_bytes)."""
    t0 = time.time()
    tts = subprocess.Popen(
        ["/opt/hatch/bin/tts", "speak", "--stream", "--text-stdin",
         "--format", "mp3"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL)
    ff = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le",
         "-ar", "16000", "-ac", "1", "pipe:1"],
        stdin=tts.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    tts.stdout.close()
    tts.stdin.write(text.encode()); tts.stdin.close()
    first = None
    n = 0
    while True:
        b = ff.stdout.read(4096)
        if not b:
            break
        if first is None:
            first = time.time() - t0
        n += len(b)
    ff.wait(); tts.wait()
    return first, time.time() - t0, n

async def main():
    ttft, first_sentence, llm_t = await llm_stream()
    print(f"LLM TTFT={ttft:.2f}s first_sentence={first_sentence!r} (streamed {llm_t:.2f}s)")
    f, tot, n = await asyncio.to_thread(tts_to_pcm, first_sentence)
    print(f"TTS first PCM byte={f:.2f}s after TTS start, total={tot:.2f}s, pcm={n} bytes "
          f"({n/32000:.2f}s audio)")
    print(f"CHAIN text-in -> first audio ~= {ttft + f:.2f}s (TTFT + TTS-first-byte, "
          f"sentence boundary already in TTFT window)")

asyncio.run(main())
