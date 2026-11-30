"""Linphone hearing regressions. No SIP connection or LLM service is needed."""
import asyncio
import sys
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipecat.audio.utils import create_stream_resampler
from pipecat.frames.frames import (
    InputAudioRawFrame, LLMContextFrame, TranscriptionFrame, TTSSpeakFrame,
    VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.tests.utils import SleepFrame, run_test

from services import LocalWhisperSTT
from sip_bot import make_call_vad


async def phone_frames():
    # Synthetic Flite voice: "can you", 700 ms quiet, "hear me". The clip
    # includes a 90 ms echo at 18% amplitude and a G.711 mu-law round trip.
    path = Path(__file__).parent / 'fixtures' / 'can_you_hear_me_8k.wav'
    if not path.is_file():
        # The .wav fixture is binary and is not in the GitHub snapshot
        # (text-only push); generate it locally or skip these tests.
        raise unittest.SkipTest("missing test fixture: " + str(path))
    resampler = create_stream_resampler(quality="QQ")  # same as SIP input
    frames = []
    with wave.open(str(path)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (8000, 1, 2)
        while chunk := wav.readframes(160):  # 20 ms of incoming phone audio
            audio = await resampler.resample(chunk, 8000, 16000)
            if audio:
                frames.append(InputAudioRawFrame(audio, 16000, 1))
    return frames


def segment(text, *, logprob=-0.2, no_speech=0.05, probabilities=(0.9,)):
    words = [SimpleNamespace(probability=p) for p in probabilities]
    return SimpleNamespace(text=text, avg_logprob=logprob,
                           no_speech_prob=no_speech, words=words)


class TestWhisperTurn(unittest.IsolatedAsyncioTestCase):
    async def decode(self, segments):
        stt = LocalWhisperSTT()
        stt._model = Mock()
        stt._model.transcribe.return_value = (iter(segments), None)
        audio = b'\x01\x00' * 16000
        return [frame async for frame in stt.run_stt(audio)]

    async def test_all_segments_reach_one_transcript_in_order(self):
        frames = await self.decode([segment(" First part."), segment(" Second part.")])
        self.assertEqual(len(frames), 1)
        self.assertIsInstance(frames[0], TranscriptionFrame)
        self.assertEqual(frames[0].text, "First part. Second part.")

    async def test_unclear_speech_asks_once_without_a_partial_transcript(self):
        cases = [
            [segment("prefix"), segment("unclear", logprob=-1.3), segment("suffix")],
            [segment("unlikely speech", no_speech=0.8), segment("suffix")],
            [segment("two words", probabilities=(0.95, 0.1))],
            [segment("no word confidence", probabilities=())],
            [],
        ]
        for segments in cases:
            with self.subTest(segments=segments):
                frames = await self.decode(segments)
                self.assertEqual(len(frames), 1)
                self.assertIsInstance(frames[0], TTSSpeakFrame)
                self.assertEqual(frames[0].text, "Could you repeat the whole sentence?")
                self.assertFalse(frames[0].append_to_context)

    async def test_short_speech_is_decoded_and_digital_silence_stays_quiet(self):
        stt = LocalWhisperSTT()
        stt._model = Mock()
        self.assertEqual([f async for f in stt.run_stt(bytes(32000))], [])
        stt._model.transcribe.assert_not_called()
        stt._model.transcribe.return_value = ([segment("Yes.")], None)
        frames = [f async for f in stt.run_stt(b'\x01\x00' * 6400)]
        self.assertEqual([f.text for f in frames], ["Yes."])


class TestPhoneTurn(unittest.TestCase):
    def test_pause_and_packet_gap_reach_llm_as_one_complete_question(self):
        async def replay():
            stt = LocalWhisperSTT(model="tiny", compute_type="int8")
            await stt.preload()
            frames = await phone_frames()
            # Hold the stream after the first two words. No frames arrive
            # during this interval (distinct from the quiet PCM in the WAV).
            frames.insert(52, SleepFrame(sleep=1.45))
            quiet = bytes(640)  # 20 ms at 16 kHz
            frames.extend(InputAudioRawFrame(quiet, 16000, 1) for _ in range(240))
            context = LLMContext(messages=[])
            user = LLMContextAggregatorPair(context).user()
            pipeline = Pipeline([make_call_vad(), stt, user])
            down, _ = await run_test(pipeline, frames_to_send=frames,
                                     start_timeout=5)
            return down, context.get_messages()

        frames, messages = asyncio.run(replay())
        self.assertEqual(sum(isinstance(f, VADUserStartedSpeakingFrame) for f in frames), 1)
        self.assertEqual(sum(isinstance(f, VADUserStoppedSpeakingFrame) for f in frames), 1)
        self.assertEqual(sum(isinstance(f, LLMContextFrame) for f in frames), 1)
        self.assertEqual([m['role'] for m in messages], ['user'])
        self.assertEqual(messages[0]['content'].lower().strip('?.'), "can you hear me")

    def test_unclear_turn_reaches_tts_without_sending_a_fragment_to_the_llm(self):
        async def replay():
            stt = LocalWhisperSTT()
            stt._model = Mock()
            stt._model.transcribe.return_value = (
                [segment("clear prefix"), segment("uncertain ending", logprob=-1.7)], None)
            context = LLMContext(messages=[])
            user = LLMContextAggregatorPair(context).user()
            pipeline = Pipeline([make_call_vad(), stt, user])
            frames = await phone_frames()
            frames.extend(InputAudioRawFrame(bytes(640), 16000, 1) for _ in range(100))
            down, _ = await run_test(pipeline, frames_to_send=frames)
            return down, context.get_messages()

        frames, messages = asyncio.run(replay())
        self.assertEqual([f.text for f in frames if isinstance(f, TTSSpeakFrame)],
                         ["Could you repeat the whole sentence?"])
        self.assertFalse(any(isinstance(f, LLMContextFrame) for f in frames))
        self.assertEqual(messages, [])

    def test_idle_watchdog_still_ends_speech_if_audio_never_resumes(self):
        async def replay():
            frames = (await phone_frames())[:52]
            frames.append(SleepFrame(sleep=3.2))
            down, _ = await run_test(make_call_vad(), frames_to_send=frames)
            return down

        frames = asyncio.run(replay())
        self.assertEqual(sum(isinstance(f, VADUserStoppedSpeakingFrame) for f in frames), 1)
