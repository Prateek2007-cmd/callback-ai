import asyncio
import logging
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import callback_watcher as watcher
import call_timing as timing
from sip_bot import SipBot, _codec_or_warning


class WatcherTests(unittest.TestCase):
    def test_completion_failure_and_timeout_preserve_output_and_restart(self):
        for outcome in (0, 1, "timeout"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as folder:
                actions = []
                def run(cmd, **kw):
                    if cmd[0] == "sudo":
                        actions.append(cmd[2])
                        return SimpleNamespace(returncode=0)
                    else:
                        actions.append("dial")
                        kw["stdout"].write(b"partial dial log\n")
                        if outcome == "timeout":
                            raise subprocess.TimeoutExpired(cmd, 300)
                    return SimpleNamespace(returncode=outcome)
                with patch.object(watcher, "BASE", Path(folder)), patch.object(
                    watcher.subprocess, "run", run), patch.object(watcher.time, "sleep"):
                    ok, note = watcher._dial_once(Mock(), "hello")
                log, = Path(folder).glob("callback-*.log")
                self.assertIn("partial dial log\n", log.read_text())
                self.assertIn(str(log), note)
                self.assertEqual(ok, outcome == 0)
                if outcome == "timeout":
                    self.assertIn("timed out", note)
                self.assertEqual(actions, ["stop", "dial", "start"])


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def test_dial_exits_as_soon_as_disconnect_signals_completion(self):
        bot = SipBot(Mock(), "target")
        bot._dial_after_register = AsyncMock()
        bot._runner = AsyncMock()
        task = asyncio.create_task(bot._run_dial())
        await asyncio.sleep(0)
        bot._runner.cancel.assert_not_awaited()
        bot._call_done.set()
        await asyncio.wait_for(task, 1)
        bot._runner.cancel.assert_awaited_once()

    async def test_transport_disconnect_finishes_answered_dial_but_rearms_listener(self):
        from config import Config
        from pipecat.transports.sip.connection import SIPConnection

        for target in ("target", None):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as folder:
                conn = Mock(spec=SIPConnection)
                bot = SipBot(Config(), target)
                bot._build_pipeline(conn)
                bot._finish_call = AsyncMock()
                with patch("sip_bot.BASE", Path(folder)):
                    await bot.transport._call_event_handler("on_dialout_answered", {})
                    await bot.transport._call_event_handler("on_client_disconnected", {})
                    await asyncio.sleep(0)
                self.assertTrue(bot._dial_answered)
                bot._finish_call.assert_awaited_once()
                self.assertEqual(bot._call_done.is_set(), target is not None)

    def test_native_decoder_visible_for_each_codec(self):
        for msg in ("Set audio decoder: opus 48000Hz 2ch",
                    "Set audio decoder: PCMA 8000Hz 1ch",
                    "Set audio decoder: PCMU 8000Hz 1ch"):
            self.assertTrue(_codec_or_warning(logging.makeLogRecord(
                dict(msg=msg, levelno=logging.DEBUG))))
        self.assertFalse(_codec_or_warning(logging.makeLogRecord(
            dict(msg="aucodec: opus/48000/2", levelno=logging.INFO))))

    async def test_first_audio_logs_each_stage_once_and_skipped_stages_are_na(self):
        stt, llm, tts = object(), object(), object()
        obs = timing.CallTiming(stt, llm, tts)
        async def frame(t, f, src=None, dst=None):
            await obs.on_push_frame(SimpleNamespace(frame=f, source=src, destination=dst,
                timestamp=t*1000000, direction=timing.FrameDirection.DOWNSTREAM))
        with patch.object(timing.logger, "info") as log:
            await frame(0, timing.VADUserStoppedSpeakingFrame(), dst=stt)
            await frame(10, timing.TranscriptionFrame("hi", "", ""), src=stt)
            await frame(12, timing.LLMContextFrame(None), dst=llm)
            await frame(42, timing.LLMTextFrame("Hello"), src=llm, dst=tts)
            text = timing.AggregatedTextFrame("Hello", "sentence", "a")
            text.will_be_spoken = True
            await frame(46, text, src=tts)
            audio = timing.TTSAudioRawFrame(bytes(20), 16000, 1, context_id="a")
            await frame(93, audio, src=tts)
            await frame(98, audio, src=tts)
            self.assertEqual(log.call_args.args[1:], (1, "10", "30", "51"))
            log.assert_called_once()
            await frame(100, timing.VADUserStoppedSpeakingFrame(), dst=stt)
            obs.finish()
            self.assertEqual(log.call_args.args[1:], (2, "n/a", "n/a", "n/a"))
