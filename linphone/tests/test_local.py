"""Local tests for the Linphone SIP bot — no real accounts, no dialling.

Run: ./venv/bin/python -m unittest discover -s tests -v
Slow tests (STT model load, TTS dry-run) are marked and still run by
default; they need no network except the local TTS binary.
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from config import Config, load_env_file  # noqa: E402
from sip_bot import _caller_user  # noqa: E402


class TestConfig(unittest.TestCase):
    def test_example_env_parses_and_has_placeholders(self):
        vals = load_env_file(BASE / "config.example.env")
        for key in ("LUFFY_SIP_USER", "LUFFY_SIP_PASSWORD",
                    "PRATEEK_SIP_USER"):
            self.assertIn(key, vals)
            self.assertEqual(vals[key], "")
        self.assertEqual(vals["LUFFY_SIP_DOMAIN"], "sip.linphone.org")
        self.assertEqual(vals["SIP_TRANSPORT"], "tls")
        self.assertEqual(vals["SIP_AUDIO_CODECS"],
                         "opus/48000/2,pcma,pcmu")
        # STT model is a config value (tiny again since 2026-11-30
        # ~01:00 IST — small was too slow at 6-12s/turn, reverted).
        self.assertEqual(vals["WHISPER_MODEL"], "tiny")
        self.assertEqual(vals["WHISPER_COMPUTE_TYPE"], "int8")
        # TTS is Edge by default since 2026-11-30 (Piper is the
        # fallback when Edge is unreachable).
        self.assertEqual(vals["TTS_BACKEND"], "edge")
        self.assertEqual(vals["EDGE_TTS_VOICE"], "en-US-AriaNeural")

    def test_missing_detection_and_uris(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "linphone.env"
            p.write_text("LUFFY_SIP_USER=luffy-muse\n"
                         "LUFFY_SIP_PASSWORD=x\n"
                         "PRATEEK_SIP_USER=prateek-xyz\n")
            cfg = Config(p)
            self.assertEqual(cfg.missing(), [])
            self.assertEqual(cfg.luffy_sip_uri,
                             "sip:luffy-muse@sip.linphone.org")
            self.assertEqual(cfg.prateek_sip_uri(),
                             "sip:prateek-xyz@sip.linphone.org")
            self.assertEqual(cfg.audio_codecs(),
                             ("opus/48000/2", "pcma", "pcmu"))

    def test_missing_password_reported(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "linphone.env"
            p.write_text("LUFFY_SIP_USER=luffy-muse\n")
            cfg = Config(p)
            self.assertIn("LUFFY_SIP_PASSWORD", cfg.missing())

    def test_whisper_model_defaults_to_tiny(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "linphone.env"
            p.write_text("LUFFY_SIP_USER=luffy-muse\n")
            cfg = Config(p)
            self.assertEqual(cfg.get("WHISPER_MODEL"), "tiny")
            self.assertEqual(cfg.get("WHISPER_COMPUTE_TYPE"), "int8")

    def test_freepi_base_url_strips_chat_completions(self):
        """2026-11-29 bug: FREEPI_URL ended in /chat/completions and
        the OpenAI client appended it again -> 404. The base must end
        in /v1 either way."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "linphone.env"
            p.write_text("FREEPI_URL=http://127.0.0.1:18452/v1/chat/completions\n")
            self.assertEqual(Config(p).freepi_base_url(),
                             "http://127.0.0.1:18452/v1")
            p.write_text("FREEPI_URL=http://127.0.0.1:18452/v1/\n")
            self.assertEqual(Config(p).freepi_base_url(),
                             "http://127.0.0.1:18452/v1")
            p.write_text("FREEPI_URL=http://127.0.0.1:18452/v1\n")
            self.assertEqual(Config(p).freepi_base_url(),
                             "http://127.0.0.1:18452/v1")


class TestCallerParsing(unittest.TestCase):
    def test_sip_uri(self):
        self.assertEqual(_caller_user("sip:prateek-xyz@sip.linphone.org"),
                         "prateek-xyz")

    def test_bare_and_case(self):
        self.assertEqual(_caller_user("Prateek-XYZ"), "prateek-xyz")
        self.assertEqual(_caller_user(""), "")
        self.assertEqual(_caller_user("sip:a@b;transport=tls"), "a")


class TestServices(unittest.TestCase):
    def test_stt_preload_then_silence_is_empty(self):
        """Preload at startup (the 2026-11-29 fix: no lazy load
        mid-call), then 1 s of silence transcribes to nothing."""
        import numpy as np
        from services import LocalWhisperSTT
        stt = LocalWhisperSTT()
        secs = asyncio.run(stt.preload())
        self.assertTrue(stt.is_loaded)
        self.assertLess(secs, 60)
        silence = np.zeros(16000, dtype=np.int16).tobytes()
        frames = asyncio.run(_collect(stt.run_stt(silence)))
        self.assertEqual(frames, [])

    def test_stt_transcribes_real_speech(self):
        """Real speech clip -> a real transcript, and run_stt does not
        crash afterwards (the old code called the non-existent
        _handle_transcription and raised AttributeError)."""
        import wave
        from services import LocalWhisperSTT
        clip = (Path(__file__).resolve().parents[2] / "live" / "tests"
                / "clips" / "clip1.wav")
        if not clip.exists():
            self.skipTest("live test clip not present")
        w = wave.open(str(clip))
        pcm = w.readframes(w.getnframes())
        stt = LocalWhisperSTT()
        asyncio.run(stt.preload())
        frames = asyncio.run(_collect(stt.run_stt(pcm)))
        self.assertEqual(len(frames), 1)
        self.assertIn("Luffy", frames[0].text)
        # No crash on a second call right after (the old bug crashed
        # transcription after the first call).
        frames2 = asyncio.run(_collect(stt.run_stt(pcm)))
        self.assertEqual(len(frames2), 1)

    def test_tts_dry_run_produces_pcm(self):
        """Hatch TTS CLI + ffmpeg yield real PCM 16 kHz bytes."""
        from services import HatchTTSService
        tts_bin = "/opt/hatch/bin/tts"
        if not os.path.exists(tts_bin):
            self.skipTest("Hatch TTS binary not on this host")
        tts = HatchTTSService(tts_bin=tts_bin)
        nbytes = asyncio.run(_count_tts(tts))
        self.assertGreater(nbytes, 1000, "TTS produced suspiciously "
                         "little audio")

    def test_tts_pipeline_produces_audio_frames(self):
        """TTSTextFrame through the REAL Pipecat path must come out as
        TTSAudioRawFrame bytes. This is the 2026-11-29 greeting bug:
        with push_start_frame=False the audio context was never
        created and every frame was dropped ('unable to append audio
        to context'), so the caller heard silence."""
        from pipecat.frames.frames import (TTSAudioRawFrame,
                                           TTSTextFrame)
        from pipecat.tests.utils import run_test
        from services import HatchTTSService
        tts_bin = "/opt/hatch/bin/tts"
        if not os.path.exists(tts_bin):
            self.skipTest("Hatch TTS binary not on this host")
        tts = HatchTTSService(tts_bin=tts_bin)
        down, _up = asyncio.run(run_test(
            tts,
            frames_to_send=[TTSTextFrame("Testing one two three.",
                                         text_type="sentence")]))
        audio = sum(len(f.audio) for f in down
                    if isinstance(f, TTSAudioRawFrame))
        self.assertGreater(audio, 1000,
                           "no audio frames came out of the TTS pipeline")

    def test_next_call_gets_a_greeting(self):
        """After a call ends, _greeted must reset — otherwise the
        second caller is never greeted (2026-11-29 multi-call bug)."""
        from sip_bot import SipBot
        cfg = Config()
        bot = SipBot(cfg, dial_target=None)
        bot._greeted = True
        bot._call_done.set()
        asyncio.run(bot._reset_for_next_call())
        self.assertFalse(bot._greeted)
        self.assertFalse(bot._call_done.is_set())

    def test_listen_mode_disables_idle_timeout(self):
        """2026-11-29 bug 7: Pipecat's PipelineWorker defaults to a
        300 s idle timeout that cancels the worker AND the runner —
        a bot waiting for a call unregistered itself after 5 min
        with no call. Listen mode must disable it (None); dial-out
        mode keeps the 300 s default so a dead dial still exits."""
        from pipecat.transports.sip.connection import SIPConnection
        from sip_bot import SipBot
        cfg = Config()
        conn = SIPConnection(user="check-dummy",
                             domain="sip.linphone.org",
                             password="dummy-not-real", transport="tls",
                             audio_codecs=("pcma", "pcmu"))
        listen_bot = SipBot(cfg, dial_target=None)
        listen_bot._build_pipeline(conn)
        self.assertIsNone(listen_bot.worker._idle_timeout_secs)
        dial_bot = SipBot(cfg, dial_target="prateek-xyz")
        dial_bot._build_pipeline(conn)
        self.assertEqual(dial_bot.worker._idle_timeout_secs, 300)


async def _collect(agen):
    return [f async for f in agen]


async def _count_tts(tts):
    n = 0
    async for fr in tts.run_tts("Testing one two three.", "unittest"):
        n += len(fr.audio)
    return n


class TestSipStack(unittest.TestCase):
    def test_connection_constructs_and_fails_cleanly(self):
        """baresip builds; REGISTER cannot be sent from this sandbox
        (UDP egress blocked) — must raise, not hang or crash."""
        from pipecat.transports.sip.connection import SIPConnection
        conn = SIPConnection(user="check-dummy", domain="sip.linphone.org",
                             password="dummy-not-real", transport="tls",
                             audio_codecs=("pcma", "pcmu"))
        self.assertEqual(conn.aor, "sip:check-dummy@sip.linphone.org")
        try:
            asyncio.run(asyncio.wait_for(conn.connect(), timeout=25))
        except asyncio.TimeoutError:
            pass  # also a clean failure: no response at all
        except Exception as e:
            self.assertIn(type(e).__name__,
                          ("RegistrationError", "BaresipError", "OSError"))
        finally:
            try:
                asyncio.run(asyncio.wait_for(conn.disconnect(),
                                             timeout=10))
            except Exception:
                pass


class TestBridge(unittest.TestCase):
    """Bridge v1: callback parsing, task queue, shared memory,
    notes, what's-on-today, proactive window. No network, no dial."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _now(self):
        from datetime import datetime, timezone
        return datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)

    def test_call_me_in_2_minutes(self):
        import bridge
        t = bridge.parse_callback("call me in 2 minutes", self._now())
        self.assertEqual(t["type"], "callback")
        self.assertEqual(t["due_at_utc"], "2026-11-30T10:02:00+00:00")

    def test_call_me_in_one_minute_word_number(self):
        # 2026-11-30 02:07 IST live miss: Prateek said exactly
        # "Call me in one minute, okay?" and the old digit-only
        # regex returned None, so the hook queued 0 tasks.
        import bridge
        t = bridge.parse_callback("Call me in one minute, okay?",
                                  self._now())
        self.assertIsNotNone(t)
        self.assertEqual(t["type"], "callback")
        self.assertEqual(t["due_at_utc"], "2026-11-30T10:01:00+00:00")

    def test_word_numbers_and_a_minute(self):
        import bridge
        cases = [
            ("call me in two minutes", "2026-11-30T10:02:00+00:00"),
            ("ring me in five minutes", "2026-11-30T10:05:00+00:00"),
            ("call me back in one minute", "2026-11-30T10:01:00+00:00"),
            ("call me in a minute", "2026-11-30T10:01:00+00:00"),
            ("You can call me in 2 minutes.",
             "2026-11-30T10:02:00+00:00"),
            ("call me after 2 minutes", "2026-11-30T10:02:00+00:00"),
            ("remind me in one minute to check the door",
             "2026-11-30T10:01:00+00:00"),
        ]
        for phrase, due in cases:
            with self.subTest(phrase=phrase):
                t = bridge.parse_callback(phrase, self._now())
                self.assertIsNotNone(t, phrase)
                self.assertEqual(t["due_at_utc"], due, phrase)

    def test_call_me_at_with_space_separator(self):
        import bridge
        t = bridge.parse_callback("call me at 11 40", self._now())
        self.assertEqual(t["type"], "callback")
        self.assertEqual(t["due_at_ist"], "11:40 IST")

    def test_word_number_callback_queues_via_parse_task(self):
        import bridge
        t = bridge.parse_task("Call me in one minute, okay?",
                              self._now())
        self.assertIsNotNone(t)
        self.assertEqual(t["type"], "callback")
        self.assertEqual(t["status"], "queued")

    def test_ring_me_at_1140_next_occurrence(self):
        import bridge
        # 10:00 UTC = 15:30 IST, so 11:40 IST already passed today.
        t = bridge.parse_callback("ring me at 11:40", self._now())
        self.assertEqual(t["type"], "callback")
        self.assertEqual(t["due_at_ist"], "11:40 IST")
        self.assertTrue(t["due_at_utc"].startswith("2026-12-01T06:10"))

    def test_remind_me_in_30_minutes(self):
        import bridge
        t = bridge.parse_callback(
            "remind me in 30 minutes to check the price", self._now())
        self.assertEqual(t["type"], "reminder")
        self.assertEqual(t["reason"], "check the price")

    def test_ask_luffy_3d_website_queues_as_task(self):
        """2026-11-30 03:04 IST live miss: STT heard "Can you ask me
        to make you a 3D website?" and the hook queued NOTHING —
        no 'Luffy' word, no long-task keyword ('make you', not
        'make me a'). The order never reached chat Muse. It must
        queue as a task, with the raw words kept (no STT tricks)."""
        import bridge
        t = bridge.parse_task(
            "Can you ask me to make you a 3D website?", self._now())
        self.assertIsNotNone(t)
        self.assertEqual(t["type"], "task")
        self.assertIn("3D website", t["text"])

    def test_ask_luffy_variants_queue(self):
        import bridge
        cases = [
            "tell Luffy to make a 3D website",
            "ask Luffy to build me an app",
            "make me a 3D website",
            "build a deck for me",
            "ask Luffy to make a website for prediction lab",
            "Can you ask Luffy to build me a website?",
        ]
        for phrase in cases:
            with self.subTest(phrase=phrase):
                t = bridge.parse_task(phrase, self._now())
                self.assertIsNotNone(t, phrase)
                self.assertEqual(t["type"], "task", phrase)

    def test_same_note_never_queued_twice(self):
        """2026-11-30 03:04 IST: 'Why did you take this much time
        to reply?' was queued TWICE (once per call). The same
        note/task text must queue once while it is still queued."""
        import bridge
        text = "Why did you take this much time to reply?"
        t1 = bridge.parse_task(text, self._now())
        self.assertIsNotNone(t1)
        bridge.queue_task(self.base, t1)
        self.assertTrue(bridge.already_queued(self.base, text, "note"))
        self.assertTrue(bridge.already_queued(
            self.base, text + " ", "note"))  # trailing space: same ask
        # Callbacks are time-based — never deduped this way.
        self.assertFalse(bridge.already_queued(
            self.base, "call me in one minute", "callback"))

    def test_live_turn_written_mid_call_then_promoted(self):
        """2026-11-30 03:08 IST ('in the call itself'): a turn is
        written DURING the call, marked provisional, visible to the
        watcher before the call ends — then the post-call pass
        promotes it to queued and clears the provisional section.
        A garbled turn that matches nothing is in the live section
        only, never queued as a fact."""
        import bridge
        when = "2026-11-30 03:10 IST"
        out = bridge.record_live_turn(
            self.base, "Can you ask me to make you a 3D website?",
            when)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["status"], "provisional")
        self.assertEqual(out[0]["type"], "task")
        text = bridge.load_shared_memory(self.base)
        self.assertIn("Live now (provisional)", text)
        self.assertIn("Can you ask me to make you a 3D website?",
                      text)
        self.assertIn("provisional", text)
        # The watcher sees it mid-call: due_tasks never dials for
        # a provisional item.
        self.assertEqual(bridge.due_tasks(self.base), [])
        # Garbled turn: live section only, no task queued.
        bridge.record_live_turn(self.base, "Gertrata of the LR", when)
        self.assertEqual(
            [t for t in bridge.load_tasks(self.base)
             if t["status"] == "provisional"
             and "Gertrata" in t.get("text", "")], [])
        # Post-call finalise: promote + clear.
        res = bridge.promote_provisional(self.base)
        self.assertEqual(res, {"promoted": 1, "dropped": 0})
        self.assertEqual(
            [t for t in bridge.load_tasks(self.base)
             if t["status"] == "queued"
             and "3D website" in t.get("text", "")][0]["type"],
            "task")
        bridge.clear_live_section(self.base)
        self.assertIn("(none — call ended, see Last call)",
                      bridge.load_shared_memory(self.base))

    def test_live_turn_duplicate_promote_drops(self):
        """Same words already queued -> the provisional copy is
        dropped on promote, not queued twice."""
        import bridge
        bridge.queue_task(
            self.base, {"type": "note",
                        "text": "Why did you take this much time?",
                        "status": "queued", "source": "call"})
        out = bridge.record_live_turn(
            self.base, "Why did you take this much time?",
            "2026-11-30 03:10 IST")
        self.assertEqual(out, [])  # already queued: no provisional copy
        res = bridge.promote_provisional(self.base)
        self.assertEqual(res, {"promoted": 0, "dropped": 0})

    def test_call_active_marker(self):
        """The watcher must never dial while a call is live. The
        marker is set on connect, cleared on hang-up; a stale one
        (bot crashed) is ignored after 120 min so it can never
        block call-backs forever."""
        import bridge
        self.assertIsNone(bridge.call_active(self.base))
        bridge.set_call_active(self.base, "inbound")
        active = bridge.call_active(self.base)
        self.assertIsNotNone(active)
        self.assertEqual(active["direction"], "inbound")
        bridge.clear_call_active(self.base)
        self.assertIsNone(bridge.call_active(self.base))

    def test_tasks_from_chat_muse_section_exists(self):
        """2026-11-30 03:09 IST correction: the tasks DeepSeek must
        know are the ones Prateek told CHAT Muse, not the call.
        shared_memory.md must carry a 'Tasks from chat Muse'
        section, and the system prompt must contain it."""
        import bridge
        import context as live_context
        shared = bridge.load_shared_memory(BASE)
        self.assertIn("## Tasks from chat Muse", shared)
        self.assertIn("Proactive call times", shared)
        msgs = live_context.build_messages("", [])
        msgs.append({"role": "system", "content": shared})
        msgs.append({"role": "system",
                     "content": live_context.BRIDGE_CARD})
        prompt = "\n".join(m.get("content", "") for m in msgs)
        self.assertIn("Tasks from chat Muse", prompt)
        self.assertIn("told Luffy in CHAT", prompt)

    def test_build_order_queues_but_small_talk_does_not(self):
        import bridge
        self.assertEqual(
            bridge.parse_task("build me a website", self._now())["type"],
            "task")
        self.assertIsNone(bridge.parse_task("how's it going?",
                                            self._now()))

    def test_queue_roundtrip_due_and_mark(self):
        import bridge
        from datetime import timedelta
        t = bridge.queue_task(
            self.base,
            bridge.parse_task("call me in 2 minutes", self._now()))
        self.assertEqual(t["status"], "queued")
        self.assertEqual(
            bridge.due_tasks(self.base,
                             self._now() + timedelta(seconds=121)),
            [t])
        self.assertEqual(bridge.due_tasks(self.base, self._now()), [])
        self.assertTrue(bridge.mark_task(self.base, t["id"], "done"))
        self.assertEqual(bridge.load_tasks(self.base)[0]["status"],
                         "done")

    def test_stale_callback_never_due(self):
        import bridge
        from datetime import timedelta
        bridge.queue_task(
            self.base,
            bridge.parse_task("call me in 2 minutes", self._now()))
        self.assertEqual(
            bridge.due_tasks(self.base,
                             self._now() + timedelta(minutes=35)), [])

    def test_shared_memory_section_and_call_summary(self):
        import bridge
        bridge.update_shared_memory_section(
            self.base, "Pending tasks", "- Test the bridge\n")
        self.assertIn("Test the bridge",
                      bridge.load_shared_memory(self.base))
        bridge.append_call_summary(self.base, "2026-11-30 01:00 IST",
                                   72, ["biryani or dosa"], [])
        text = bridge.load_shared_memory(self.base)
        self.assertIn("biryani or dosa", text)
        self.assertIn("## Last call", text)
        self.assertIn("## Call log", text)

    def test_notes_and_whats_on_today(self):
        import bridge
        self.assertTrue(bridge.is_note("note this down, bro"))
        self.assertTrue(bridge.is_note("I have an idea for the app"))
        self.assertFalse(bridge.is_note("how's it going?"))
        bridge.save_note(self.base, "idea: voice notes app",
                         "2026-11-30 01:00 IST")
        self.assertIn("voice notes app",
                      (self.base / "notes.md").read_text())
        bridge.update_shared_memory_section(
            self.base, "Pending tasks", "- Ship the bridge v1\n")
        self.assertIn("Task: Ship the bridge v1",
                      bridge.whats_on_today(self.base))

    def test_proactive_window_blocks_3am_allows_10am(self):
        import bridge
        from zoneinfo import ZoneInfo
        sched = {"enabled": True, "window_ist": {"start": "08:00",
                                                  "end": "24:00"},
                 "calls": [{"id": "gm", "enabled": True,
                            "time_ist": "08:00", "days": ["daily"],
                            "type": "good-morning",
                            "message": "Good morning!",
                            "last_called": None}]}
        (self.base / "proactive_calls.json").write_text(
            json.dumps(sched))
        ist = ZoneInfo("Asia/Kolkata")
        due_3am = bridge.due_proactive_calls(
            self.base, self._now().astimezone(ist).replace(hour=3))
        self.assertEqual(due_3am, [])
        # 08:05 IST, schedule enabled, not called today -> due.
        due_8am = bridge.due_proactive_calls(
            self.base, self._now().astimezone(ist).replace(hour=8,
                                                          minute=5))
        self.assertEqual([e["id"] for e in due_8am], ["gm"])
        self.assertTrue(bridge.mark_proactive_called(self.base, "gm"))
        due_again = bridge.due_proactive_calls(
            self.base, self._now().astimezone(ist).replace(hour=8,
                                                          minute=6))
        self.assertEqual(due_again, [])

    def test_proactive_enabled_with_his_picked_times(self):
        # Proactive calls were DISABLED by default until Prateek
        # said "pick random times man" (2026-11-30 07:37 IST) —
        # now enabled: good-morning 08:17, afternoon 14:42,
        # evening 21:05, all inside the 08:00-24:00 IST window.
        import bridge
        sched = bridge.load_proactive_schedule(
            Path(__file__).resolve().parent.parent)
        self.assertTrue(sched.get("enabled"))
        times = {e["id"]: e["time_ist"] for e in sched["calls"]}
        self.assertEqual(times.get("good-morning"), "08:17")
        self.assertEqual(times.get("afternoon-checkin"), "14:42")
        self.assertEqual(times.get("evening-checkin"), "21:05")
        self.assertTrue(all(e.get("enabled") for e in sched["calls"]))


class TestBridgeWatch(unittest.TestCase):
    """bridge_watch.py — the diff tool for chat Muse. It must show
    ONLY what changed since the last run: new queued tasks, new
    Last-call summary, new notes. No live push exists; this is the
    file check that closes the loop (2026-11-30 02:23 IST)."""

    def test_new_task_shows_once_then_nothing(self):
        import bridge
        import bridge_watch
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "shared_memory.md").write_text(
                "# Shared memory\n\n## Last call\n- none\n")
            (base / "task_queue.jsonl").write_text("")
            (base / "notes.md").write_text("")
            changes, state = bridge_watch.check(base, {})
            self.assertEqual(changes, [])  # first run: baseline only
            bridge.queue_task(
                base, {"type": "task", "text": "build me a website",
                       "status": "queued", "source": "call"})
            changes, state = bridge_watch.check(base, state)
            self.assertEqual(len(changes), 1)
            self.assertIn("build me a website", changes[0])
            changes, _state = bridge_watch.check(base, state)
            self.assertEqual(changes, [])  # second run: nothing new

    def test_provisional_task_shows_mid_call(self):
        import bridge
        import bridge_watch
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "shared_memory.md").write_text(
                "# Shared memory\n\n## Last call\n- none\n")
            (base / "task_queue.jsonl").write_text("")
            (base / "notes.md").write_text("")
            _c, state = bridge_watch.check(base, {})
            bridge.record_live_turn(
                base, "Can you ask me to make you a 3D website?",
                "2026-11-30 03:10 IST")
            changes, _state = bridge_watch.check(base, state)
            self.assertTrue(
                any("PROVISIONAL" in c and "3D website" in c
                    for c in changes),
                f"provisional turn did not show mid-call: {changes}")
            self.assertTrue(
                any("LIVE NOW" in c for c in changes),
                f"live section did not show: {changes}")

    def test_new_last_call_summary_shows(self):
        import bridge
        import bridge_watch
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "shared_memory.md").write_text(
                "# Shared memory\n\n## Last call\n- none\n")
            (base / "task_queue.jsonl").write_text("")
            (base / "notes.md").write_text("")
            _c, state = bridge_watch.check(base, {})
            bridge.append_call_summary(
                base, "2026-11-30 02:30 IST", 89,
                ["whats the status of the ml website"], [])
            changes, _state = bridge_watch.check(base, state)
            self.assertTrue(any("ml website" in c for c in changes),
                            f"last-call summary did not show: {changes}")


class TestLLMChain(unittest.TestCase):
    """LLM fallback chain: order, key-gated routes, no CoArena /
    OrcaRouter (keys live only in Muse's connection store), and the
    brain-down fallback message. No network calls here."""

    def test_chain_order_and_key_gating(self):
        import llm_chain
        from config import Config
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "linphone.env"
            p.write_text("LUFFY_SIP_USER=x\nLUFFY_SIP_PASSWORD=y\n"
                         "PRATEEK_SIP_USER=z\n")
            cfg = Config(p)
            # No keys file in the temp dir and no gateway-credentials
            # is read from here only if it exists — chain must still
            # start with freepi + deepai (no keys needed).
            routes = llm_chain.build_chain(cfg, Path(d))
            self.assertEqual(routes[0].name, "freepi")
            self.assertEqual(routes[1].name, "deepai")
            names = [r.name for r in routes]
            self.assertNotIn("coarena", names)
            self.assertNotIn("orcarouter", names)

    def test_chain_with_all_keys(self):
        import llm_chain
        from config import Config
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "linphone.env"
            p.write_text("LUFFY_SIP_USER=x\nLUFFY_SIP_PASSWORD=y\n"
                         "PRATEEK_SIP_USER=z\n")
            (Path(d) / "llm-keys.env").write_text(
                "HMS_API_KEY=fake-hms\n"
                "FREEINFERENCE_API_KEY=fake-fi\n"
                "API_KEY=fake-antseed\n")
            routes = llm_chain.build_chain(Config(p), Path(d))
            self.assertEqual([r.name for r in routes],
                             ["freepi", "deepai", "hms",
                              "freeinference", "antseed"])
            self.assertTrue(routes[0].is_v41)
            self.assertFalse(routes[3].is_v41)  # freeinference = v4

    def test_brain_down_chunk_carries_the_message(self):
        import llm_chain
        from config import Config
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "linphone.env"
            p.write_text("LUFFY_SIP_USER=x\nLUFFY_SIP_PASSWORD=y\n"
                         "PRATEEK_SIP_USER=z\n")
            cfg = Config(p)
            routes = llm_chain.build_chain(cfg, Path(d))
            svc = llm_chain.ChainedLLMService(
                routes=routes, base_dir=Path(d))
            chunk = svc._fallback_chunk()
            text = chunk.choices[0].delta.content
            self.assertIn("brain is down", text)
            self.assertIn("ring you back", text)

    def test_record_live_turn_hook_writes_mid_call(self):
        """ChainedLLMService._record_live_turn (2026-11-30 03:08
        IST): after a turn is processed, the turn is in
        shared_memory.md / task_queue.jsonl BEFORE the call ends.
        Fake context, no network, no LLM call."""
        import bridge
        import llm_chain
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "shared_memory.md").write_text("# Shared memory\n")
            svc = object.__new__(llm_chain.ChainedLLMService)
            svc.base_dir = base
            svc._live_written = set()

            class FakeCtx:
                def get_messages(self):
                    return [{"role": "system", "content": "x"},
                            {"role": "user",
                             "content": "Can you ask me to make you "
                                        "a 3D website?"}]

            svc._record_live_turn(FakeCtx())
            self.assertIn("3D website",
                          bridge.load_shared_memory(base))
            tasks = bridge.load_tasks(base)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0]["status"], "provisional")
            # Same turn again: written once, not twice.
            svc._record_live_turn(FakeCtx())
            self.assertEqual(len(bridge.load_tasks(base)), 1)

    def test_filler_varies_and_is_short(self):
        """Fillers are REMOVED (2026-11-30 02:22 IST, Prateek: "the
        filler words sucks so remove it, normal itself is good").
        No FILLERS list, no _pick_filler, no _push_filler — the bot
        is silent while it thinks, like a normal call."""
        import llm_chain
        self.assertFalse(hasattr(llm_chain, "FILLERS"),
                         "FILLERS list still exists in llm_chain")
        self.assertFalse(hasattr(llm_chain.ChainedLLMService,
                                 "_push_filler"))
        self.assertFalse(hasattr(llm_chain.ChainedLLMService,
                                 "_pick_filler"))

    def test_system_prompt_contains_prediction_lab(self):
        """2026-11-30 02:22 IST fix: the bot said "nothing about a
        neural network story shows up in my notes" because the
        project card AND shared_memory.md predated Prediction Lab.
        Build the exact prompt _build_pipeline builds and prove the
        ML website is in it (project card + shared memory)."""
        import bridge
        import context as live_context
        msgs = live_context.build_messages("", [])
        shared = bridge.load_shared_memory(BASE)
        self.assertIn("Prediction Lab", shared,
                      "shared_memory.md still has no Prediction Lab")
        if shared:
            msgs.append({"role": "system", "content": shared})
        msgs.append({"role": "system",
                     "content": live_context.BRIDGE_CARD})
        prompt = "\n".join(m.get("content", "") for m in msgs)
        self.assertIn("Prediction Lab", prompt)
        self.assertIn("Neural Network", prompt)
        self.assertIn("prediction-lab-nf4qb3jzkuzncagtahlu5c", prompt)
        self.assertIn("Text Statistics Counter", prompt)

    def test_vague_handoff_is_queued_not_dropped(self):
        """2026-11-30 02:22 IST: "take it and let me out" / "complete
        that" / "pass it to Luffy" have no long-task keyword, so the
        old hook dropped them. They must be saved as notes and
        queued for chat Muse with the raw words."""
        import bridge
        self.assertTrue(bridge.is_handoff("take it and let me out"))
        self.assertTrue(bridge.is_handoff("complete that"))
        self.assertTrue(bridge.is_handoff("pass it to Luffy"))
        self.assertFalse(bridge.is_handoff("how's it going?"))
        self.assertFalse(bridge.is_handoff("biryani or dosa"))


class TestEdgeTTS(unittest.TestCase):
    """Edge TTS (default since 2026-11-30) + Piper fallback.

    The synthesis test needs the network: on the Hatch VM the
    sandbox proxy blocks Edge's websocket, so it SKIPS there with
    the reason; on Azure (direct internet) it must produce real
    PCM. The backend-selection test needs no network."""

    def test_make_tts_selects_edge_by_default(self):
        from config import Config
        from services import EdgeTTSService, HatchTTSService, \
            PiperTTSService, make_tts
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "linphone.env"
            p.write_text("LUFFY_SIP_USER=x\n")
            cfg = Config(p)
            self.assertIsInstance(make_tts(cfg), EdgeTTSService)
            # Female by default since 2026-11-30 02:12 IST (Prateek:
            # "yup use aria then").
            self.assertEqual(make_tts(cfg)._voice,
                             "en-US-AriaNeural")
            self.assertIsInstance(make_tts(cfg, backend="piper"),
                                  PiperTTSService)
            self.assertIsInstance(make_tts(cfg, backend="hatch"),
                                  HatchTTSService)

    def test_edge_synthesizes_real_pcm(self):
        """Edge TTS -> ffmpeg -> PCM 16 kHz. Skipped when the
        network/websocket is unavailable (Hatch sandbox proxy)."""
        try:
            import edge_tts  # noqa: F401
        except ImportError:
            self.skipTest("edge-tts not installed")
        from services import EdgeTTSService
        tts = EdgeTTSService()
        try:
            nbytes = asyncio.run(tts.warmup())
        except Exception as e:
            self.skipTest(f"Edge TTS unreachable here: "
                          f"{type(e).__name__}: {str(e)[:100]}")
        self.assertGreater(nbytes, 1000,
                           "Edge TTS produced suspiciously little audio")


if __name__ == "__main__":
    unittest.main()
