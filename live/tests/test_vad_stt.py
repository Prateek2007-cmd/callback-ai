#!/usr/bin/env python3
"""Step 3 test: Silero VAD + Parakeet streaming STT on recorded clips.

Feeds each 16 kHz mono WAV in 100 ms chunks through the streaming
recognizer, records wall-clock latency per clip, and prints the
transcript next to the expected text for a manual WER eyeball.
"""
import sys, time, wave, pathlib
import numpy as np
import sherpa_onnx

BASE = pathlib.Path(__file__).resolve().parent.parent
MODEL = BASE / "models" / "parakeet-int8-streaming-560ms"
VAD_MODEL = BASE / "models" / "silero-vad" / "silero_vad.onnx"

EXPECTED = {
    "clip1": "Hi Luffy, how is the Eclipse project going today?",
    "clip2": "Can you build me a report on the weather in Hyderabad for tomorrow, please?",
    "clip3": "Hmm, yeah, I think we should try the new design first.",
}

def load_wav(path):
    with wave.open(str(path)) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        n = w.getnframes()
        data = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
    return data

def main():
    t0 = time.time()
    rec = sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(MODEL / "tokens.txt"),
        encoder=str(MODEL / "encoder.int8.onnx"),
        decoder=str(MODEL / "decoder.int8.onnx"),
        joiner=str(MODEL / "joiner.int8.onnx"),
        num_threads=2,
        sample_rate=16000,
        decoding_method="greedy_search",
        enable_endpoint_detection=True,
        rule1_min_trailing_silence=1.2,
        rule2_min_trailing_silence=0.6,
        model_type="nemo_transducer",
    )
    print(f"[load] recognizer ready in {time.time()-t0:.2f}s", flush=True)

    vad = sherpa_onnx.VoiceActivityDetector(
        sherpa_onnx.VadModelConfig(
            silero_vad=sherpa_onnx.SileroVadModelConfig(
                model=str(VAD_MODEL), threshold=0.5, min_silence_duration=0.25,
                min_speech_duration=0.25, window_size=512,
            ),
            sample_rate=16000, num_threads=1,
        ),
        buffer_size_in_seconds=60,
    )
    print("[load] VAD ready", flush=True)

    clips = sorted((BASE / "tests" / "clips").glob("clip*.wav"))
    for clip in clips:
        samples = load_wav(clip)
        dur = len(samples) / 16000
        stream = rec.create_stream()
        # VAD: feed in 512-sample windows, count speech windows
        speech_windows = 0
        total_windows = 0
        t_start = time.time()
        chunk = int(16000 * 0.1)  # 100 ms chunks into the recognizer
        for i in range(0, len(samples), chunk):
            seg = samples[i:i + chunk]
            stream.accept_waveform(16000, seg)
            while rec.is_ready(stream):
                rec.decode_stream(stream)
            # VAD on 512-sample windows inside this chunk
            for j in range(0, len(seg), 512):
                w = seg[j:j + 512]
                if len(w) < 512:
                    break
                total_windows += 1
                vad.accept_waveform(w)
                if not vad.empty():
                    while not vad.empty():
                        _ = vad.front()
                        vad.pop()
                        speech_windows += 1
        stream.input_finished()
        while not rec.is_endpoint(stream):
            rec.decode_stream(stream)
            if not rec.is_ready(stream):
                break
        # drain remaining
        for _ in range(20):
            rec.decode_stream(stream)
        result = rec.get_result(stream)
        lat = time.time() - t_start
        name = clip.stem
        print(f"\n[{name}] audio={dur:.2f}s wall={lat:.2f}s "
              f"rtf={lat/dur:.2f} vad_speech={speech_windows}/{total_windows} windows")
        print(f"  expected: {EXPECTED.get(name)}")
        print(f"  got:      {result}")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
