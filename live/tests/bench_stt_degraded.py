#!/usr/bin/env python3
"""Same matrix as bench_stt_v22.py but on phone-degraded clips (d_p*.wav)."""
import sys, time, wave, pathlib
import numpy as np
BASE = pathlib.Path(__file__).resolve().parent.parent
CLIPDIR = BASE / "tests" / "stt2"
PHRASES = {
    "p1": "call me", "p2": "ring me in two minutes", "p3": "call me in 2 minutes",
    "p4": "call me after two minutes", "p5": "Eclipse", "p6": "Prateek",
    "p7": "ring me when it is done", "p8": "call me in five minutes",
    "p9": "how is the Eclipse project going", "p10": "call me in 2 minutes bro",
}
OLD_PROMPT = ("Luffy, Eclipse, Prateek, Hyderabad, Vasavi, "
              "tbpp, AERIS-TWIN, Dusk Run, Solstice Drift.")
NEW_PROMPT = ("Prateek is talking to Luffy on a phone call. "
              "Call me. Ring me in two minutes. Call me in 2 minutes. "
              "Ring me when it is done. Eclipse, Prateek, Hyderabad, "
              "Vasavi, tbpp, AERIS-TWIN, Dusk Run, Solstice Drift.")
def norm(s):
    return (s.lower().replace("two", "2").replace("five", "5")
             .replace("one", "1").replace(",", "").replace(".", "").strip())
def load_wav(path):
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
def run(model_size, beam, prompt, label):
    from faster_whisper import WhisperModel
    t0 = time.time()
    m = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=2, num_workers=1)
    print(f"\n### {label} (load {time.time()-t0:.1f}s)")
    rtfs, exact = [], 0
    for name in sorted(PHRASES):
        samples = load_wav(CLIPDIR / f"d_{name}.wav")
        dur = len(samples) / 16000
        t = time.time()
        segs, _ = m.transcribe(samples, beam_size=beam, language="en", vad_filter=False, initial_prompt=prompt)
        text = "".join(s.text for s in segs).strip()
        wall = time.time() - t
        rtfs.append(wall / dur)
        ok = norm(text) == norm(PHRASES[name])
        exact += ok
        print(f"  {name} [{'OK ' if ok else 'MISS'}] audio={dur:.2f}s wall={wall:.2f}s rtf={wall/dur:.2f} :: {text!r}")
    print(f"  exact {exact}/10  mean RTF {sum(rtfs)/len(rtfs):.2f}  max RTF {max(rtfs):.2f}")
if __name__ == "__main__":
    which = sys.argv[1]
    if which == "tiny1": run("tiny", 1, OLD_PROMPT, "tiny beam=1 old-prompt (CURRENT production) on DEGRADED audio")
    if which == "tiny5": run("tiny", 5, NEW_PROMPT, "tiny beam=5 new-prompt on DEGRADED audio")
    if which == "base5": run("base", 5, NEW_PROMPT, "base beam=5 new-prompt on DEGRADED audio")
