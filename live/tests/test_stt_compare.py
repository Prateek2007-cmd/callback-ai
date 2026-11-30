#!/usr/bin/env python3
"""Compare Parakeet (threads=1/2/4) vs faster-whisper tiny on the same clips.

Measures wall-clock per clip (load excluded) and prints transcripts.
"""
import sys, time, wave, pathlib
import numpy as np

BASE = pathlib.Path(__file__).resolve().parent.parent
MODEL = BASE / "models" / "parakeet-int8-streaming-560ms"
CLIPS = sorted((BASE / "tests" / "clips").glob("clip*.wav"))

def load_wav(path):
    with wave.open(str(path)) as w:
        n = w.getnframes()
        return np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0

def run_parakeet(threads):
    import sherpa_onnx
    t0 = time.time()
    rec = sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(MODEL / "tokens.txt"),
        encoder=str(MODEL / "encoder.int8.onnx"),
        decoder=str(MODEL / "decoder.int8.onnx"),
        joiner=str(MODEL / "joiner.int8.onnx"),
        num_threads=threads, sample_rate=16000,
        decoding_method="greedy_search", enable_endpoint_detection=False,
        model_type="nemo_transducer",
    )
    load = time.time() - t0
    out = []
    for clip in CLIPS:
        samples = load_wav(clip)
        stream = rec.create_stream()
        t = time.time()
        chunk = 1600
        for i in range(0, len(samples), chunk):
            stream.accept_waveform(16000, samples[i:i + chunk])
            while rec.is_ready(stream):
                rec.decode_stream(stream)
        stream.input_finished()
        for _ in range(30):
            rec.decode_stream(stream)
        out.append((clip.stem, time.time() - t, len(samples) / 16000,
                    rec.get_result(stream)))
    print(f"[parakeet threads={threads}] load={load:.1f}s")
    for name, wall, dur, text in out:
        print(f"  {name}: audio={dur:.2f}s wall={wall:.2f}s rtf={wall/dur:.2f} :: {text}")

def run_fw(model_size):
    from faster_whisper import WhisperModel
    t0 = time.time()
    m = WhisperModel(model_size, device="cpu", compute_type="int8")
    load = time.time() - t0
    print(f"[faster-whisper {model_size}] load={load:.1f}s")
    for clip in CLIPS:
        samples = load_wav(clip)
        t = time.time()
        # pass ndarray to bypass av decode (av version rejects metadata_errors kwarg)
        segs, _ = m.transcribe(samples, beam_size=1, vad_filter=False,
                               language="en")
        text = "".join(s.text for s in segs).strip()
        wall = time.time() - t
        print(f"  {clip.stem}: audio={len(samples)/16000:.2f}s wall={wall:.2f}s "
              f"rtf={wall/(len(samples)/16000):.2f} :: {text}")

if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("all", "parakeet"):
        run_parakeet(4)
    if which in ("all", "fw"):
        run_fw("tiny")
