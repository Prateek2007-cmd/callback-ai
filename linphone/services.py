"""Voice services for the Linphone SIP bot — the SAME brain as the live
server (~/workspace/luffy-call/live/server.py), re-expressed as Pipecat
services so the SIP transport can drive them:

- STT: faster-whisper TINY, int8, CPU — one transcript per caller turn.
  Uncertain speech triggers a request to repeat the sentence.
  No hotwords, word-fix maps, fuzzy tricks or initial-prompt priming (Prateek's rule). Model is WHISPER_MODEL
  from config (default "tiny" since 2026-11-30 ~01:00 IST — "small"
  was tried, 6-12 s turns were too slow; speed wins).
- LLM: the fallback chain in llm_chain.py (FreePi DeepSeek v4.1
  Flash first, then DeepAI, 100milionseek, FreeInference, Antseed).
  Only delta.content is read; reasoning_content deltas are ignored,
  same as server.py.
- TTS: Microsoft Edge TTS by default since 2026-11-30 (free, no key,
  en-US-AriaNeural — female, US, the most human Edge voice; picked
  2026-11-30 02:12 IST at Prateek's word, "yup use aria then"),
  piped through ffmpeg to PCM 16 kHz. Piper is the offline fallback
  when Edge is unreachable; the Hatch TTS CLI remains for this VM.
  See make_tts() and the warm-up fallback in sip_bot.py.

None of these services invent a new brain: same STT model, same LLM
chain, same system prompt (imported from live/context.py).
"""
import asyncio
import os
import subprocess
import time
from typing import AsyncGenerator

import numpy as np
from loguru import logger

from pipecat.frames.frames import Frame, TranscriptionFrame, TTSAudioRawFrame, TTSSpeakFrame
from pipecat.services.settings import STTSettings, TTSSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.services.tts_service import TTSService
from pipecat.utils.time import time_now_iso8601

# Model name / compute type come from config (WHISPER_MODEL /
# WHISPER_COMPUTE_TYPE in linphone.env, see config.py). Defaults:
# tiny, int8. "small" is still a valid value — set WHISPER_MODEL=small
# to retry it with no code change (hears better, 6-12 s turns).
STT_MODEL = os.environ.get("WHISPER_MODEL", "tiny")
STT_COMPUTE_TYPE = os.environ.get("WHISPER_COMPUTE_TYPE", "int8")
STT_BEAM_SIZE = 5
STT_MAX_NO_SPEECH_PROB = 0.6
STT_MIN_AVG_LOGPROB = -1.0
STT_MIN_WORD_PROB = 0.30


class LocalWhisperSTT(SegmentedSTTService):
    """Local faster-whisper STT on VAD-delimited segments.

    Segments arrive as raw int16 PCM at 16 kHz (wants_wav_segments
    False, segment_sample_rate 16000) — the format faster-whisper
    reads directly, no WAV header to misinterpret as audio.
    """

    def __init__(self, model: str | None = None,
                 compute_type: str | None = None, **kwargs):
        # Explicit arg wins; else WHISPER_MODEL env; else module
        # default ("small"). SipBot passes the Config value, so
        # linphone.env is the single source of truth at runtime.
        self._model_name = model or STT_MODEL
        self._compute_type = compute_type or STT_COMPUTE_TYPE
        super().__init__(sample_rate=16000,
                         settings=STTSettings(model=self._model_name,
                                              language="en"),
                         **kwargs)
        self._model = None
        self._user_id = ""

    @property
    def wants_wav_segments(self) -> bool:
        return False

    @property
    def segment_sample_rate(self) -> int:
        return 16000

    def _load(self):
        if self._model is None:
            from faster_whisper import WhisperModel
            t0 = time.time()
            self._model = WhisperModel(
                self._model_name, device="cpu",
                compute_type=self._compute_type,
                cpu_threads=2, num_workers=1)
            logger.info(f"STT faster-whisper {self._model_name} "
                        f"{self._compute_type} ready "
                        f"in {time.time() - t0:.1f}s")

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    async def preload(self) -> float:
        """Load the model NOW, in a thread — call this at bot startup,
        BEFORE registration, so no call ever waits on a cold model.
        (2026-11-29 bug: the model loaded lazily mid-call, 18.5 s in,
        and the caller's early speech was lost.) Returns load seconds."""
        t0 = time.time()
        await asyncio.to_thread(self._load)
        return time.time() - t0

    def _transcribe(self, pcm_bytes: bytes) -> str | None:
        """Return the whole transcript, an empty string for silence, or None to ask again."""
        samples = (np.frombuffer(pcm_bytes, dtype=np.int16)
                   .astype(np.float32) / 32768.0)
        if not samples.any():
            return ""
        self._load()
        segs, _ = self._model.transcribe(
            samples, beam_size=STT_BEAM_SIZE, language="en",
            vad_filter=False, word_timestamps=True, temperature=0.0,
            # Review every decoded window here, including uncertain ones.
            no_speech_threshold=None)
        kept = []
        for s in segs:
            if s.no_speech_prob > STT_MAX_NO_SPEECH_PROB:
                logger.info(f"STT dropped non-speech "
                            f"(no_speech_prob={s.no_speech_prob:.2f}): "
                            f"{s.text.strip()!r}")
                return None
            if s.avg_logprob < STT_MIN_AVG_LOGPROB:
                logger.info(f"STT dropped low-confidence "
                            f"(avg_logprob={s.avg_logprob:.2f}): "
                            f"{s.text.strip()!r}")
                return None
            if not s.words or any(word.probability < STT_MIN_WORD_PROB
                                  for word in s.words):
                return None
            kept.append(s.text.strip())
        return " ".join(kept).strip() or None

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        text = await asyncio.to_thread(self._transcribe, audio)
        if text is None:
            # Speak directly without putting a fragment in the caller's history.
            yield TTSSpeakFrame("Could you repeat the whole sentence?",
                                append_to_context=False)
        elif text:
            # Yield the transcript; the base class (_push_segment_frames)
            # pushes it downstream and marks it finalized. Do NOT call
            # self._handle_transcription — no such method exists on
            # Pipecat 1.17's STTService (2026-11-29 bug: that call raised
            # AttributeError and crashed transcription after the call).
            logger.info(f"STT: {text}")
            yield TranscriptionFrame(text, self._user_id,
                                     time_now_iso8601(), "en")


class HatchTTSService(TTSService):
    """TTS via the Hatch CLI, same as the live server.

    tts speak --stream --text-stdin --format mp3 | ffmpeg -> s16le
    16 kHz mono. Audio is yielded as TTSAudioRawFrame chunks as ffmpeg
    produces them; the Pipecat output transport paces playback.
    """

    def __init__(self, tts_bin: str = "/opt/hatch/bin/tts", **kwargs):
        # push_start_frame=True is REQUIRED: the base class only creates
        # the audio context (and the TTSStartedFrame) when it is set.
        # Built-in HTTP TTS services all pass it. With the default False,
        # _start_audio_context() is a no-op, the context is never created,
        # and every yielded frame is dropped with "unable to append audio
        # to context" — the exact silence on the 2026-11-29 call-back.
        super().__init__(sample_rate=16000,
                         settings=TTSSettings(model="hatch-tts",
                                              voice=None, language="en"),
                         push_start_frame=True, push_stop_frames=True,
                         **kwargs)
        self._tts_bin = tts_bin

    async def warmup(self) -> int:
        """Synthesize a short sentence, discarding the audio. Call at
        bot startup, BEFORE registration, so a broken TTS binary is
        caught before a call, not during the greeting."""
        nbytes = 0
        async for fr in self.run_tts("Testing one two three.", "warmup"):
            nbytes += len(fr.audio)
        return nbytes

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        proc = await asyncio.create_subprocess_exec(
            self._tts_bin, "speak", "--stream", "--text-stdin",
            "--format", "mp3",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        ff = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-i", "pipe:0",
            "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        pump = asyncio.create_task(self._pump(proc, ff))
        try:
            proc.stdin.write(text.encode())
            await proc.stdin.drain()
            proc.stdin.close()
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        ff.stdout.read(3200), timeout=15)
                except asyncio.TimeoutError:
                    logger.warning("Hatch TTS ffmpeg read timed out")
                    break
                if not chunk:
                    break
                yield TTSAudioRawFrame(chunk, 16000, 1,
                                       context_id=context_id)
        finally:
            for p in (ff, proc):
                try:
                    p.kill()
                except Exception:
                    pass
            pump.cancel()
            try:
                await asyncio.wait_for(pump, timeout=2)
            except Exception:
                pass

    @staticmethod
    async def _pump(proc, ff):
        try:
            while True:
                b = await proc.stdout.read(8192)
                if not b:
                    break
                ff.stdin.write(b)
                await ff.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                ff.stdin.close()
            except Exception:
                pass


# One loaded Piper voice per model path, per process, with a shared
# lock for synthesis. Loading the same ONNX voice twice in one
# process is 7-19x slower (measured on Azure 2026-11-29: 1st load
# 1.1 s, 2nd 7.8 s, 3rd 9.0 s, 19.4 s inside a pipeline run) — long
# enough for Pipecat's audio-context timeout (~6 s) to expire, so
# the greeting is dropped as "completed with no audio" and the caller
# hears silence. The cache makes every later instance's load instant.
# _PIPER_LOAD_LOCK serializes cache-check + load across instances so
# two instances never both pay for a slow load.
_PIPER_VOICE_CACHE: dict = {}
_PIPER_LOAD_LOCK = None  # created lazily (threading.Lock, no loop)


class PiperTTSService(TTSService):
    """TTS via Piper (offline, CPU) — for hosts without the Hatch CLI
    (Azure VM, Prateek's laptop).

    The voice is loaded ONCE, in-process, at startup (see warmup()),
    and every turn synthesizes against that loaded voice — no `piper`
    subprocess spawn and no ONNX reload per turn. If the `piper`
    Python package is missing, it falls back to the `piper` CLI
    subprocess (same flags as before). Piper emits raw PCM at the
    voice model's native rate (22050 Hz for en_US-lessac-medium);
    Pipecat resamples to the pipeline rate as frames play.
    """

    def __init__(self, piper_bin: str = "piper", voice: str = "",
                 sample_rate: int = 22050, **kwargs):
        # push_start_frame=True is REQUIRED — see HatchTTSService above.
        # Without it the greeting audio is dropped with "unable to append
        # audio to context" (2026-11-29 call-back: 50x repeats, silence).
        super().__init__(sample_rate=16000,
                         settings=TTSSettings(model="piper",
                                              voice=voice or None,
                                              language="en"),
                         push_start_frame=True, push_stop_frames=True,
                         **kwargs)
        self._piper_bin = piper_bin
        self._voice = voice
        self._native_rate = sample_rate
        self._voice_obj = None
        self._voice_lock = asyncio.Lock()
        self._voice_failed = False

    def _load_voice_sync(self):
        """Load the ONNX voice in-process (blocking — call in a thread).

        Shared per process via _PIPER_VOICE_CACHE: a second load of
        the same model is 7-19x slower (see above) and would stall a
        greeting past the audio-context timeout. The module load lock
        makes cache-check + load atomic across instances."""
        import threading
        global _PIPER_LOAD_LOCK
        if self._voice_obj is not None or self._voice_failed:
            return self._voice_obj
        if _PIPER_LOAD_LOCK is None:
            _PIPER_LOAD_LOCK = threading.Lock()
        with _PIPER_LOAD_LOCK:
            entry = _PIPER_VOICE_CACHE.get(self._voice)
            if entry is not None:
                voice, _lock = entry
                self._voice_obj = voice
                return voice
            from piper import PiperVoice
            config_path = self._voice + ".json"
            import os as _os
            voice = PiperVoice.load(
                self._voice,
                config_path if _os.path.exists(config_path) else None)
            _PIPER_VOICE_CACHE[self._voice] = (voice, threading.Lock())
            self._voice_obj = voice
            logger.info(f"Piper voice loaded in-process: {self._voice}")
            return voice

    def _synthesize_sync(self, voice, text: str):
        """Synthesize in a thread, under the voice's shared lock."""
        _voice, lock = _PIPER_VOICE_CACHE.get(self._voice, (voice, None))
        if lock is not None:
            with lock:
                return list(_voice.synthesize(text))
        return list(voice.synthesize(text))

    async def warmup(self) -> int:
        """Load the voice and synthesize a short sentence, discarding the
        audio. Call at bot startup, BEFORE registration, so a broken
        voice/binary is caught before a call, not during the greeting.
        Returns PCM bytes synthesized. Falls back to the CLI if the
        in-process package is unavailable."""
        if not self._voice:
            raise RuntimeError("Piper TTS needs PIPER_VOICE set to a "
                               ".onnx voice model file")
        nbytes = 0
        try:
            async with self._voice_lock:
                voice = await asyncio.to_thread(self._load_voice_sync)
            if voice is not None:
                chunks = await asyncio.to_thread(
                    self._synthesize_sync, voice,
                    "Testing one two three.")
                nbytes = sum(len(c.audio_int16_bytes) for c in chunks)
                return nbytes
        except Exception as e:
            # In-process path failed (no piper package, bad voice file):
            # fall through to the CLI subprocess path below.
            self._voice_failed = True
            logger.warning(f"Piper in-process load failed ({e}); "
                           f"falling back to piper CLI subprocess")
        async for fr in self._run_tts_cli("Testing one two three.",
                                          "warmup"):
            nbytes += len(fr.audio)
        return nbytes

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        if not self._voice:
            raise RuntimeError("Piper TTS needs PIPER_VOICE set to a "
                               ".onnx voice model file")
        # In-process path (preferred): voice already loaded at startup.
        voice = None
        if not self._voice_failed:
            try:
                async with self._voice_lock:
                    voice = await asyncio.to_thread(self._load_voice_sync)
            except Exception as e:
                self._voice_failed = True
                logger.warning(f"Piper in-process load failed ({e}); "
                               f"falling back to piper CLI subprocess")
        if voice is not None:
            # synthesize() is blocking and sentence-based: run it in a
            # thread, then yield the chunks. Synthesis runs under the
            # voice's shared lock (see _synthesize_sync), so two
            # service instances sharing one cached voice never
            # synthesize against it at the same time.
            chunks = await asyncio.to_thread(
                self._synthesize_sync, voice, text)
            for c in chunks:
                b = c.audio_int16_bytes
                if b:
                    yield TTSAudioRawFrame(b, c.sample_rate, 1,
                                           context_id=context_id)
            return
        async for fr in self._run_tts_cli(text, context_id):
            yield fr

    async def _run_tts_cli(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        """CLI subprocess fallback: `piper --model VOICE --output-raw`."""
        proc = await asyncio.create_subprocess_exec(
            self._piper_bin, "--model", self._voice, "--output-raw",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            proc.stdin.write(text.encode())
            await proc.stdin.drain()
            proc.stdin.close()
            while True:
                chunk = await asyncio.wait_for(
                    proc.stdout.read(4096), timeout=15)
                if not chunk:
                    break
                yield TTSAudioRawFrame(chunk, self._native_rate, 1,
                                       context_id=context_id)
        finally:
            try:
                proc.kill()
            except Exception:
                pass


def make_tts(cfg, backend: str | None = None) -> TTSService:
    """Pick the TTS backend from config (or an explicit override).
    'edge' (Microsoft Edge TTS, free, no key) is the default since
    2026-11-30 — most human voice; 'piper' is the offline fallback
    (Azure) and 'hatch' is this VM's CLI."""
    backend = (backend or cfg.get("TTS_BACKEND", "edge")).lower()
    if backend == "piper":
        return PiperTTSService(piper_bin=cfg.get("PIPER_BIN", "piper"),
                               voice=cfg.get("PIPER_VOICE", ""))
    if backend == "edge":
        return EdgeTTSService(
            voice=cfg.get("EDGE_TTS_VOICE",
                          "en-US-AriaNeural"),
            rate=cfg.get("EDGE_TTS_RATE", "+5%"),
            proxy=cfg.get("EDGE_TTS_PROXY", "") or None,
            ca_file=cfg.get("EDGE_TTS_CA_FILE", "") or None)
    if backend != "hatch":
        logger.warning(f"Unknown TTS_BACKEND {backend!r}, using 'hatch'")
    return HatchTTSService(tts_bin=cfg.get("TTS_BIN", "/opt/hatch/bin/tts"))


class EdgeTTSService(TTSService):
    """TTS via Microsoft Edge TTS (edge-tts package, free, no key).

    Cloud voices over a websocket; the bot runs on Azure (direct
    internet), where this just works. Audio arrives as MP3 and is
    piped through ffmpeg to PCM 16 kHz mono, streamed as ffmpeg
    produces it (same pattern as HatchTTSService).

    Voice (2026-11-30, tested on Azure): en-US-AriaNeural — female,
    US, the most human Edge voice (Prateek, 02:12 IST: "yup use
    aria then"). en-IN-NeerjaExpressiveNeural was picked 02:11 IST
    and superseded by Aria before it ever spoke on a call; the male
    alternative is en-IN-PrabhatNeural. Rate "+5%" keeps it brisk.

    Hatch VM caveat: the sandbox egress proxy MITMs TLS and mangles
    the websocket handshake (101 "Invalid connection header"), so
    Edge synthesis cannot be verified from Hatch. If EDGE_TTS_CA_FILE
    is set, its PEM is loaded into edge-tts' SSL context (Hatch CA
    for sandbox testing); on Azure leave it unset.
    """

    def __init__(self, voice: str = "en-US-AriaNeural",
                 rate: str = "+5%", pitch: str = "+0Hz",
                 proxy: str | None = None, ca_file: str | None = None,
                 **kwargs):
        # push_start_frame=True is REQUIRED — see HatchTTSService above.
        super().__init__(sample_rate=16000,
                         settings=TTSSettings(model="edge-tts",
                                              voice=voice or None,
                                              language="en"),
                         push_start_frame=True, push_stop_frames=True,
                         **kwargs)
        self._voice = voice
        self._rate = rate
        self._pitch = pitch
        self._proxy = proxy
        if ca_file:
            try:
                import edge_tts.network as _net
                _net.SSL_CTX.load_verify_locations(cafile=ca_file)
                logger.info(f"Edge TTS: loaded extra CA from {ca_file}")
            except Exception as e:
                logger.warning(f"Edge TTS: could not load CA file "
                               f"{ca_file}: {e}")

    async def warmup(self) -> int:
        """Synthesize a short sentence, discarding the audio. Call at
        bot startup, BEFORE registration, so a dead Edge endpoint is
        caught before a call, not during the greeting."""
        nbytes = 0
        async for fr in self.run_tts("Testing one two three.", "warmup"):
            nbytes += len(fr.audio)
        return nbytes

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        import edge_tts
        ff = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-i", "pipe:0",
            "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)

        async def _feed():
            try:
                comm = edge_tts.Communicate(
                    text, self._voice, rate=self._rate,
                    pitch=self._pitch, proxy=self._proxy)
                async for chunk in comm.stream():
                    if chunk.get("type") == "audio" and chunk.get("data"):
                        ff.stdin.write(chunk["data"])
                        await ff.stdin.drain()
            finally:
                try:
                    ff.stdin.close()
                except Exception:
                    pass

        feed = asyncio.create_task(_feed())
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        ff.stdout.read(3200), timeout=20)
                except asyncio.TimeoutError:
                    logger.warning("Edge TTS ffmpeg read timed out")
                    break
                if not chunk:
                    break
                yield TTSAudioRawFrame(chunk, 16000, 1,
                                       context_id=context_id)
        finally:
            feed.cancel()
            try:
                await asyncio.wait_for(feed, timeout=2)
            except Exception:
                pass
            try:
                ff.kill()
            except Exception:
                pass
            # A failed feed (network down, bad voice) must surface —
            # the caller (warm-up / --check) falls back to Piper.
            if feed.done() and not feed.cancelled():
                exc = feed.exception()
                if exc is not None:
                    raise exc
