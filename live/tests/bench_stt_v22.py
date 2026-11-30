#!/usr/bin/env python3
"""STT benchmark for Luffy Call v2.2 (workstream A).

Compares faster-whisper tiny vs base, beam_size 1 vs 5, old vs new
initial_prompt, on 10 TTS-rendered tricky phrases. Prints RTF + transcript.
Run from ~/workspace/luffy-call/live with the venv python.
"""
import sys, time, wave, pathlib
import numpy as np

BASE = pathlib.Path(__file__).resolve().parent.parent
CLIPDIR = BASE / "tests" / "stt2"
PHRASES = {
    "p1": "call me",
    "p2": "ring me in two minutes",
    "p3": "call me in 2 minutes",
    "p4": "call me after two minutes",
    "p5": "Eclipse",
    "p6": "Prateek",
    "p7": "ring me when it is done",
    "p8": "call me in five minutes",
    "p9": "how is the Eclipse project going",
    "p10": "call me in 2 minutes bro",
}
OLD_PROMPT = ("Luffy, Eclipse, Prateek, Hyderabad, Vasavi, "
              "tbpp, AERIS-TWIN, Dusk Run, Solstice Drift.")
NEW_PROMPT = ("Prateek is talking to Luffy on a phone call. "
              "Call me. Ring me in two minutes. Call me in 2 minutes. "
              "Ring me when it is done. Eclipse, Prateek, Hyderabad, "
              "Vasavi, tbpp, AERIS-TWIN, Dusk Run, Solstice Drift.")

def load_wav(path):
    with wave.open(str(path)) as w:
        n = w.getnframes()
        return np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0

def run(model_size, beam, prompt, label):
    from faster_whisper import WhisperModel
    t0 = time.time()
    m = WhisperModel(model_size, device="cpu", compute_type="int8",
                     cpu_threads=2, num_workers=1)
    load = time.time() - t0
    print(f"\n### {label} (load {load:.1f}s)")
    total_rtf = []
    for name in sorted(PHRASES):
        samples = load_wav(CLIPDIR / f"{name}.wav")
        dur = len(samples) / 16000
        t = time.time()
        segs, _ = m.transcribe(samples, beam_size=beam, language="en",
                               vad_filter=False, initial_prompt=prompt)
        text = "".join(s.text for s in segs).strip()
        wall = time.time() - t
        rtf = wall / dur
        total_rtf.append(rtf)
        ok = "OK " if text.lower().strip(" .") == PHRASES[name].lower() else "MISS"
        print(f"  {name} [{ok}] audio={dur:.2f}s wall={wall:.2f}s rtf={rtf:.2f} :: {text!r} (want {PHRASES[name]!r})")
    print(f"  mean RTF: {sum(total_rtf)/len(total_rtf):.2f}  max RTF: {max(total_rtf):.2f}")

if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("all", "tiny1"):
        run("tiny", 1, OLD_PROMPT, "tiny beam=1 old-prompt (CURRENT production)")
    if which in ("all", "tiny5"):
        run("tiny", 5, NEW_PROMPT, "tiny beam=5 new-prompt")
    if which in ("all", "base1"):
        run("base", 1, NEW_PROMPT, "base beam=1 new-prompt")
    if which in ("all", "base5"):
        run("base", 5, NEW_PROMPT, "base beam=5 new-prompt")
