#!/usr/bin/env python3
"""Luffy on Linphone — SIP bot (Pipecat native SIP / baresip).

One process = one call. Two modes:

  listen  (default)  Register as Muse's Linphone account and wait.
                     An inbound call from Prateek's Linphone username
                     is answered; any other caller is rejected.
  --dial <user>      Register, then place an outbound SIP call to
                     Prateek's Linphone username and talk live.

The brain is the SAME as the live server: faster-whisper tiny STT
(confidence-gated only), DeepSeek v4.1 Flash via the LLM fallback
chain (llm_chain.py: FreePi -> DeepAI -> 100milionseek ->
FreeInference -> Antseed), Hatch TTS CLI — see services.py.
No vendor agent, no PSTN, no card, no KYC.

Bridge v1 (2026-11-30): the call bot reads shared_memory.md at call
start, queues long tasks to task_queue.jsonl when the call ends, and
saves notes to notes.md. callback_watcher.py dials due call-backs
and (when enabled) proactive caring calls. See README.

WHERE THIS RUNS — read first:
  The Hatch VM blocks UDP egress (verified 2026-11-29: any UDP send
  raises PermissionError, and TCP to sip.linphone.org:5061 is
  intercepted by the egress proxy). Native SIP CANNOT register from
  this VM: connect() fails immediately with
  "RegistrationError: REGISTER could not be sent: Operation not
  permitted". That is an environment limit, not a code bug.
  Run this bot on a host with real internet UDP instead:
    * the Azure VM (antseed-gateway, public IP) — see README, or
    * Prateek's laptop (Windows + WSL2, per Pipecat's note that the
      sip extra needs Linux/macOS, Windows via WSL2).
  --check proves everything that CAN be proven on this VM.

Usage:
  cp config.example.env linphone.env   # fill in the two usernames +
                                       # Muse's Linphone password (never
                                       # paste passwords in chat)
  ./venv/bin/python sip_bot.py              # listen for inbound calls
  ./venv/bin/python sip_bot.py --dial       # ring Prateek (only at an
                                            # agreed test time — never
                                            # dial without his OK)
  ./venv/bin/python sip_bot.py --check      # local verification, no dial,
                                            # no real credentials needed
"""
import argparse
import asyncio
import logging
import sys
import time
from contextlib import suppress
from pathlib import Path

BASE = Path(__file__).resolve().parent
LIVE_DIR = Path.home() / "workspace" / "luffy-call" / "live"
if not (LIVE_DIR / "context.py").is_file():
    # Azure / laptop deploy: context.py is shipped next to the bot
    # (see README — copy live/context.py into this folder at deploy).
    LIVE_DIR = BASE
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(LIVE_DIR))

import context as live_context  # noqa: E402  (Luffy card + project card)

from call_timing import CallTiming

import bridge  # noqa: E402  (shared memory + task queue + notes)
import llm_chain  # noqa: E402  (LLM fallback chain)
from config import Config  # noqa: E402
from services import LocalWhisperSTT, make_tts  # noqa: E402

from loguru import logger  # noqa: E402
from pipecat.audio.vad.silero import SileroVADAnalyzer  # noqa: E402
from pipecat.audio.vad.vad_analyzer import VADParams  # noqa: E402
from pipecat.frames.frames import TTSTextFrame  # noqa: E402
from pipecat.pipeline.pipeline import Pipeline  # noqa: E402
from pipecat.pipeline.worker import PipelineParams, PipelineWorker  # noqa: E402
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.processors.aggregators.llm_response_universal import (  # noqa: E402
    LLMContextAggregatorPair)
from pipecat.processors.audio.vad_processor import VADProcessor  # noqa: E402
from pipecat.services.openai.llm import OpenAILLMService  # noqa: E402
from pipecat.transports.sip.connection import SIPConnection  # noqa: E402
from pipecat.transports.sip.transport import SIPParams, SIPTransport  # noqa: E402
from pipecat.workers.runner import WorkerRunner  # noqa: E402

try:
    from baresip.errors import RegistrationError
except Exception:  # pragma: no cover - very old baresip layout
    RegistrationError = Exception

LOGIN_HELP = ("Linphone login failed — check the bot username, password, "
              "SIP transport and network access.")
GREETING_FALLBACK = "Hey, it's Luffy. What's up?"


REGISTRATION_SECONDS = 240
RENEW_AFTER_SECONDS = REGISTRATION_SECONDS - 60
RETRY_AFTER_SECONDS = 30


def _codec_or_warning(record):
    # The stack announces the actual receive codec when it installs its decoder.
    return record.levelno >= logging.WARNING or "Set audio decoder:" in record.getMessage()


def make_call_vad() -> VADProcessor:
    # Quiet PCM can be a pause between words. Missing packets tell us
    # even less, so allow a longer gap before the idle watchdog fires.
    analyzer = SileroVADAnalyzer(
        sample_rate=16000,
        params=VADParams(confidence=0.5, start_secs=0.25,
                         stop_secs=1.2, min_volume=0.6))
    return VADProcessor(vad_analyzer=analyzer, audio_idle_timeout=2.5)


def _caller_user(sip_from: str) -> str:
    """'sip:prateek123@sip.linphone.org' -> 'prateek123' ('' if unknown)."""
    s = (sip_from or "").strip()
    if s.lower().startswith("sip:"):
        s = s[4:]
    return s.split("@")[0].split(";")[0].strip().lower()


class SipBot:
    def __init__(self, cfg: Config, dial_target: str | None,
                 debug_sip: bool = False):
        self.cfg = cfg
        self.dial_target = dial_target
        self.debug_sip = debug_sip
        self.worker: PipelineWorker | None = None
        self.transport: SIPTransport | None = None
        self._runner: WorkerRunner | None = None
        self._fatal_error: str | None = None
        self._dial_answered = False
        self._registered = asyncio.Event()
        self._greeted = False
        self._call_done = asyncio.Event()
        # Bridge v1: filled in per call, read back when it ends.
        self._llm_context = None
        self._call_started_at: float | None = None
        self._call_finished = False
        self._call_direction = "unknown"
        # Preloaded at startup (see _warmup), before registration, so
        # no call ever waits on a cold model or a cold voice.
        self._stt: LocalWhisperSTT | None = None
        self._tts = None

    async def _warmup(self) -> bool:
        """Pre-load everything a call needs, BEFORE registration.

        Order matters: STT model, TTS voice, then a real LLM round-trip.
        Any failure here is loud and fatal — a bot that registers but
        cannot hear, speak, or think is worse than a bot that refuses
        to start (2026-11-29: all three failed silently mid-call).
        Returns True when every warm-up passed."""
        t_all = time.time()
        # 1. STT model (WHISPER_MODEL, default tiny, int8).
        try:
            stt = LocalWhisperSTT(
                model=self.cfg.get("WHISPER_MODEL", "tiny"),
                compute_type=self.cfg.get("WHISPER_COMPUTE_TYPE", "int8"))
            secs = await stt.preload()
        except Exception:
            logger.error("Speech model could not load — check WHISPER_MODEL "
                         "and allow its first download, or use a local model path.")
            return False
        logger.info(f"Warm-up: STT "
                    f"{self.cfg.get('WHISPER_MODEL', 'tiny')} ready "
                    f"in {secs:.1f}s")
        self._stt = stt
        # 2. TTS voice/binary — synthesize once, discard the audio.
        # Try the configured backend first, then Piper as fallback
        # (Edge needs the cloud; if it is unreachable the bot must
        # still talk, not go silent). A backend that produces <=1000
        # bytes counts as failed.
        tts = None
        tts_backend_used = None
        tried = set()
        for backend in (self.cfg.get("TTS_BACKEND", "edge"), "piper",
                        "hatch"):
            if backend in tried:
                continue
            tried.add(backend)
            if backend == tts_backend_used:
                continue
            try:
                cand = make_tts(self.cfg, backend=backend)
                nbytes = await cand.warmup()
            except Exception as e:
                logger.warning(f"Warm-up: TTS backend {backend} failed: "
                               f"{type(e).__name__}: {e}")
                continue
            if nbytes <= 1000:
                logger.warning(f"Warm-up: TTS backend {backend} "
                               f"produced only {nbytes} bytes")
                continue
            tts = cand
            tts_backend_used = backend
            logger.info(f"Warm-up: TTS ready via {backend} "
                        f"({nbytes} bytes dry-run)")
            break
        if tts is None:
            logger.error("No text-to-speech backend worked — check FFmpeg and Edge "
                         "access or configure a local Piper voice.")
            return False
        self._tts = tts
        # 3. LLM — probe the whole fallback chain with a REAL chat
        # completion per route (not just GET /v1/models). Unlike STT/
        # TTS, a dead brain is NOT fatal any more: the bot still
        # registers, answers calls, speaks the brain-down message and
        # queues the caller's words for chat Muse (llm_chain.py).
        # A route that is down now may come back mid-call — every
        # turn retries the chain from route 1.
        routes = llm_chain.build_chain(self.cfg, BASE)
        logger.info(f"Warm-up: LLM chain has {len(routes)} routes: "
                    + ", ".join(r.name for r in routes))
        results = await llm_chain.probe_routes(routes)
        working = [r for r, ok, _ in results if ok]
        for route, ok, detail in results:
            logger.info(f"Warm-up: LLM route {route.name} "
                        f"({'OK' if ok else 'DOWN'}) — {detail}")
        if working:
            logger.info(f"Warm-up: LLM ready via {working[0].name} "
                        f"in {time.time() - t_all:.1f}s total")
        else:
            logger.warning("Warm-up: ALL LLM routes down — registering "
                           "anyway; calls will hear the brain-down "
                           "message and their words will be queued. Check the "
                           "key, endpoint and model in llm-keys.env or start your gateway.")
        return True

    async def _reset_for_next_call(self):
        """One process serves many calls: after a call ends, the next
        caller must get a greeting too. (2026-11-29 bug: _greeted stayed
        True after the first call, so a second call would never be
        greeted — and the listen loop's restart gap is what made
        Prateek see 'user has not been found'.)"""
        self._greeted = False
        self._call_done.clear()
        self._call_finished = False
        self._call_started_at = None
        self._call_direction = "unknown"
        try:
            bridge.clear_call_active(BASE)
        except Exception:
            pass

    async def _finish_call(self):
        """Bridge v1 — runs once when a call ends: finalise what the
        live in-call writer already recorded, then read what Prateek
        asked for from the LLM context, queue the tasks the call bot
        cannot do live, save notes/ideas, and write a short summary
        into shared_memory.md. Never crashes the disconnect handler:
        a failure here only logs, the service stays registered.

        Order matters (2026-11-30 03:08 IST): (1) promote the
        provisional items the live writer recorded during the call
        — a garbled provisional line that matches no task pattern
        was never queued, so it stays only in the Last-call summary
        as raw words, never as a fact. (2) Parse any turn the live
        writer missed, with per-call dedupe: the same words twice
        in one call queue once. (3) Clear the provisional section.
        (4) Write the Last-call summary — this is the write DeepSeek
        does itself, in the hook, not just in the prompt."""
        if self._call_finished:
            return
        self._call_finished = True
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            # 1. Promote what was written live during the call.
            promoted = bridge.promote_provisional(BASE)
            if promoted["promoted"] or promoted["dropped"]:
                logger.info(f"Bridge: promoted "
                            f"{promoted['promoted']} provisional, "
                            f"dropped {promoted['dropped']} duplicates")
            if self._llm_context is None:
                bridge.clear_live_section(BASE)
                return
            msgs = self._llm_context.get_messages()
            user_turns = [m.get("content", "") for m in msgs
                          if isinstance(m, dict)
                          and m.get("role") == "user"
                          and isinstance(m.get("content"), str)]
            user_turns = [t.strip() for t in user_turns if t.strip()]
            if not user_turns:
                bridge.clear_live_section(BASE)
                return
            now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
            when = now_ist.strftime("%Y-%m-%d %H:%M IST")
            queued = []
            # 2. Parse turns the live writer missed — dedupe: the
            # same normalised words queue once per call, and never
            # twice if an identical task is already queued (the
            # 2026-11-30 03:04 IST duplicate note was queued once
            # per call, twice in total, for the same question).
            seen = set()
            for turn in user_turns:
                n = bridge._norm(turn)
                if n in seen:
                    continue
                seen.add(n)
                task = bridge.parse_task(turn)
                if task is not None:
                    if task.get("type") in ("callback", "reminder"):
                        queued.append(bridge.queue_task(BASE, task))
                    elif not bridge.already_queued(
                            BASE, turn, task["type"]):
                        queued.append(bridge.queue_task(BASE, task))
                elif bridge.is_handoff(turn):
                    # parse_task now returns a note for vague
                    # hand-offs; this is only a backstop.
                    if not bridge.already_queued(BASE, turn, "note"):
                        bridge.save_note(BASE, turn, when)
                        queued.append(bridge.queue_task(BASE, {
                            "type": "note", "text": turn,
                            "status": "queued",
                            "source": "call-handoff"}))
                if bridge.is_note(turn):
                    bridge.save_note(BASE, turn, when)
            duration = (time.time() - self._call_started_at
                        if self._call_started_at else 0.0)
            # 3. Provisional section is done — it was promoted above.
            bridge.clear_live_section(BASE)
            # 4. DeepSeek writes the summary itself, in this hook.
            bridge.append_call_summary(BASE, when, duration,
                                       user_turns, queued)
            logger.info(f"Bridge: call finished "
                        f"({self._call_direction}, {duration:.0f}s) — "
                        f"{len(user_turns)} user turns, "
                        f"{len(queued)} tasks queued")
        except Exception as e:
            logger.error(f"Bridge: _finish_call failed (call summary "
                         f"not saved): {type(e).__name__}: {e}")

    async def _shutdown(self, reason: str):
        """End the runner from an event handler (fatal errors only)."""
        if self._runner is not None:
            await self._runner.end(reason=reason)

    async def _renew_registration(self, connection: SIPConnection):
        await self._registered.wait()  # Startup owns the first REGISTER.
        delay = RENEW_AFTER_SECONDS
        while True:
            await asyncio.sleep(delay)
            try:
                # Pipecat 1.17 exposes no refresh method on SIPConnection.
                # Use its existing baresip agent. register() waits for REGISTER_OK.
                await connection._ua.register(timeout=10)
            except Exception as error:
                delay = RETRY_AFTER_SECONDS
                logger.warning(f"Linphone re-registration failed ({error}); "
                               f"retrying in {delay}s")
            else:
                logger.info("Linphone re-registration confirmed by registrar")
                delay = RENEW_AFTER_SECONDS

    def _build_connection(self) -> SIPConnection:
        trace = self.debug_sip or self.cfg.get("SIP_TRACE") == "1"
        return SIPConnection(
            user=self.cfg.get("LUFFY_SIP_USER"),
            domain=self.cfg.get("LUFFY_SIP_DOMAIN"),
            password=self.cfg.get("LUFFY_SIP_PASSWORD"),
            transport=self.cfg.get("SIP_TRANSPORT", "tls"),
            audio_codecs=self.cfg.audio_codecs(),
            reg_interval=REGISTRATION_SECONDS,
            # SIP trace captures the full SDP + baresip debug log.
            # Use it (SIP_TRACE=1 / --debug-sip) when diagnosing a
            # failure such as the outbound ENOSYS [38] — without it
            # the answer's negotiated codec/encryption is invisible.
            sip_trace=trace,
            native_log_level="debug",
        )

    def _build_pipeline(self, connection: SIPConnection) -> PipelineWorker:
        transport = SIPTransport(
            connection,
            SIPParams(audio_in_enabled=True, audio_out_enabled=True,
                      audio_in_sample_rate=16000,
                      audio_out_sample_rate=16000,
                      auto_answer=False),  # we gate inbound callers first
        )
        self.transport = transport

        vad = make_call_vad()
        # Reuse the services preloaded by _warmup() — never build cold
        # ones here (a cold STT load mid-call lost the caller's speech
        # on 2026-11-29). Fall back to fresh instances only if warm-up
        # was skipped (e.g. a direct _build_pipeline call in tests).
        stt = (self._stt if self._stt is not None
               else LocalWhisperSTT(
                   model=self.cfg.get("WHISPER_MODEL", "tiny"),
                   compute_type=self.cfg.get("WHISPER_COMPUTE_TYPE",
                                             "int8")))
        # Brain: the fallback chain (llm_chain.py). Every turn tries
        # FreePi -> DeepAI -> 100milionseek -> FreeInference -> Antseed;
        # if all are down it speaks the brain-down message and queues
        # the caller's words for chat Muse instead of pretending.
        llm = llm_chain.ChainedLLMService(
            routes=llm_chain.build_chain(self.cfg, BASE),
            base_dir=BASE,
            settings=OpenAILLMService.Settings(
                model=self.cfg.get("FREEPI_MODEL", "deepseek-v4.1-flash"),
                temperature=0.7, max_tokens=200))
        tts = self._tts if self._tts is not None else make_tts(self.cfg)

        # System prompt: Luffy card + project card, then the shared
        # memory (kept up to date by chat Muse and by past calls) and
        # the bridge card (how hand-offs to chat Muse work). The
        # hardcoded cards stay as fallback if shared_memory.md is
        # missing or empty.
        messages = live_context.build_messages("", [])
        shared = bridge.load_shared_memory(BASE)
        if shared:
            messages.append(
                {"role": "system",
                 "content": "Shared memory — up to date, read it, use "
                            "it for 'what's on today' and for what "
                            "Luffy already did:\n" + shared})
        messages.append({"role": "system",
                         "content": live_context.BRIDGE_CARD})
        context = LLMContext(messages=messages)
        self._llm_context = context
        aggregators = LLMContextAggregatorPair(context)

        pipeline = Pipeline([
            transport.input(),
            vad,
            stt,
            aggregators.user(),
            llm,
            tts,
            transport.output(),
            aggregators.assistant(),
        ])
        timing = CallTiming(stt, llm, tts)
        worker = PipelineWorker(
            pipeline, observers=[timing],
            params=PipelineParams(audio_in_sample_rate=16000,
                                  audio_out_sample_rate=16000),
            # 2026-11-29 bug 7: Pipecat's PipelineWorker defaults to
            # idle_timeout_secs=300 (IDLE_TIMEOUT_SECS) with
            # cancel_on_idle_timeout=True — after 5 min with no
            # speaking/transcription frames it cancels the worker AND
            # the runner, so a bot waiting for a call unregisters
            # itself ("Idle timeout detected... Bot stopped",
            # 2026-11-29 22:44 test). In listen mode there IS no
            # activity before a call arrives, so disable the timeout
            # (None = no idle monitor at all) and wait indefinitely.
            # In dial-out mode keep the 300 s default, so a dial that
            # never gets answered still exits instead of hanging.
            idle_timeout_secs=None if self.dial_target is None else 300,
        )
        self.worker = worker

        @worker.event_handler("on_idle_timeout")
        async def on_pipeline_idle_timeout(worker):
            logger.warning("Pipeline idle timeout fired — worker "
                           "stopping (dial mode only; listen mode "
                           "disables the idle timeout)")

        # --- transport events ---
        @transport.event_handler("on_dialin_ready")
        async def on_dialin_ready(transport, aor):
            logger.info(f"Registered on Linphone as {aor} — "
                        f"waiting for calls")
            self._registered.set()

        @transport.event_handler("on_dialin_connected")
        async def on_dialin_connected(transport, data):
            logger.info(f"Inbound call connected from "
                        f"{data.get('sipFrom', '?')}")
            self._call_direction = "inbound"

        @transport.event_handler("on_dialout_answered")
        async def on_dialout_answered(transport, data):
            logger.info(f"Outbound call answered "
                        f"({data.get('destination', '?')})")
            self._dial_answered = True
            self._call_direction = "dial-out"

        @transport.event_handler("on_client_connected")
        async def on_client_connected(transport, participant):
            self._call_started_at = time.time()
            # Live-call marker: the watcher must never stop this
            # service to dial while Prateek is talking (2026-11-30
            # 03:08 IST). Removed on disconnect.
            try:
                bridge.set_call_active(BASE, self._call_direction)
            except Exception:
                pass
            await self._greet_once()

        @transport.event_handler("on_client_disconnected")
        async def on_client_disconnected(transport, participant):
            logger.info("Call ended (participant left)")
            timing.finish()
            timing.turn = 0
            await self._finish_call()
            try:
                bridge.clear_call_active(BASE)
            except Exception:
                pass
            self._call_done.set()
            # Stay registered for the next call — reset the greeting so
            # the next caller is greeted too (see _reset_for_next_call).
            if self.dial_target is None:
                await self._reset_for_next_call()

        @transport.event_handler("on_dialout_error")
        async def on_dialout_error(transport, data):
            logger.error(f"Dial-out error: {data}")
            self._call_done.set()

        @transport.event_handler("on_dialin_error")
        async def on_dialin_error(transport, data):
            logger.error(f"Dial-in error: {data}")
            self._call_done.set()

        @transport.event_handler("on_error")
        async def on_error(transport, error):
            # A failed REGISTER is fatal: without registration the bot
            # can neither receive nor place calls. Pipecat reports it
            # as an event (not an exception), so without this the
            # process would sit idle forever — verified 2026-11-29.
            if "register" not in str(error).lower():
                logger.error(f"Transport error: {error}")
                return
            if self._fatal_error is None:
                self._fatal_error = str(error)
                logger.error(LOGIN_HELP)
                asyncio.create_task(
                    self._shutdown("registration failed"))

        # --- inbound caller gate: answer ONLY Prateek ---
        # The transport's own "incoming" handler returns without
        # answering when auto_answer=False, so this handler decides.
        async def on_incoming(connection, data):
            caller = _caller_user(str(data.get("sipFrom", "")))
            expected = self.cfg.get("PRATEEK_SIP_USER").lower()
            if caller and caller == expected:
                logger.info(f"Incoming call from {caller} — answering")
                try:
                    await connection.answer()
                except Exception as e:
                    logger.error(f"Failed to answer: {e}")
            else:
                logger.warning(f"Incoming call from unexpected caller "
                               f"{caller or '?'} — rejecting")
                try:
                    await connection.reject()
                except Exception as e:
                    logger.error(f"Failed to reject: {e}")

        async def on_closed(connection, data):
            # An unanswered dial has no participant-disconnected event.
            if self.dial_target is not None and not data.get("established"):
                self._call_done.set()

        connection.add_event_handler("call_closed", on_closed)
        connection.add_event_handler("incoming", on_incoming)
        return worker

    async def _greet_once(self):
        if self._greeted or self.worker is None:
            return
        self._greeted = True
        greeting = self.cfg.get("LINPHONE_GREETING") or GREETING_FALLBACK
        logger.info("Greeting Prateek first")
        await self.worker.queue_frame(TTSTextFrame(greeting, text_type="sentence"))

    async def _dial_after_register(self):
        """Dial-out mode: wait for REGISTER OK, then ring Prateek."""
        try:
            await asyncio.wait_for(self._registered.wait(), timeout=60)
        except asyncio.TimeoutError:
            logger.error("Registration never completed — not dialling")
            self._call_done.set()
            return
        target = self.dial_target or self.cfg.prateek_sip_uri()
        if "@" not in target:
            target = (f"sip:{target}@"
                      f"{self.cfg.get('LUFFY_SIP_DOMAIN')}")
        logger.info(f"Dialling {target} ...")
        session_id, error = await self.transport.start_dialout(
            {"sipUri": target})
        if error:
            logger.error(f"Dial failed: {error}")
            self._call_done.set()
        else:
            logger.info(f"Dial started (session {session_id[:8]})")

    async def _run_dial(self):
        await self._dial_after_register()
        await self._call_done.wait()
        # The remote leg is gone. Queued TTS no longer has a listener.
        await self._runner.cancel(reason="dial ended")

    async def run(self):
        # Warm up FIRST (STT model, TTS voice, real LLM round-trip),
        # before registration — a call must never wait on a cold model.
        # A failed warm-up refuses to register: fail loudly now, not
        # silently in the middle of Prateek's call.
        if not await self._warmup():
            return 2
        connection = self._build_connection()
        worker = self._build_pipeline(connection)
        runner = WorkerRunner()
        self._runner = runner
        await runner.add_workers(worker)
        dial_task = None
        renewal_task = None
        if self.dial_target is not None:
            dial_task = asyncio.create_task(self._run_dial())
        else:
            renewal_task = asyncio.create_task(self._renew_registration(connection))
        try:
            await runner.run()
        except RegistrationError:
            if self._fatal_error is None:
                logger.error(LOGIN_HELP)
            return 2
        except Exception as e:
            logger.error(f"Bot failed: {type(e).__name__}: {e}")
            return 1
        finally:
            if dial_task is not None:
                dial_task.cancel()
            if renewal_task is not None:
                renewal_task.cancel()
                with suppress(asyncio.CancelledError):
                    await renewal_task
        if self._fatal_error:
            logger.info("Bot stopped: registration failed")
            return 2
        if self.dial_target is not None and not self._dial_answered:
            return 1
        logger.info("Bot stopped (call ended or worker finished)")
        return 0


# ---- --check: everything verifiable without accounts or dialling -----
async def run_check(cfg: Config) -> int:
    print("== Linphone SIP bot — local check (no dial, no real accounts) ==")
    ok = True
    tts = None       # TTS service that worked in section 4 (if any)
    tts_backend = None
    nbytes = 0

    def report(name: str, passed: bool, detail: str = ""):
        nonlocal ok
        ok = ok and passed
        print(f"[{'PASS' if passed else 'FAIL'}] {name}"
              + (f" — {detail}" if detail else ""))

    # 1. Config shape (INFO ONLY — --check runs before accounts exist,
    # so missing keys are expected, not a failure. No values printed.)
    missing = [k for k in ("LUFFY_SIP_USER", "LUFFY_SIP_PASSWORD",
                           "PRATEEK_SIP_USER")
               if not cfg.get(k)]
    if missing:
        print(f"[INFO] config keys missing (expected before setup): "
              f"{', '.join(missing)} — copy config.example.env to "
              f"linphone.env (see README step 1)")
    else:
        print("[PASS] config keys present in linphone.env / env "
              "(values not shown)")
    report("SIP domain", cfg.get("LUFFY_SIP_DOMAIN") == "sip.linphone.org",
           cfg.get("LUFFY_SIP_DOMAIN"))
    report("SIP transport is tls (Linphone needs it; UDP 488s)",
           cfg.get("SIP_TRANSPORT") == "tls", cfg.get("SIP_TRANSPORT"))
    report("audio codecs offer opus first, pcma/pcmu fallback",
           cfg.audio_codecs() == ("opus/48000/2", "pcma", "pcmu"),
           ",".join(cfg.audio_codecs()))

    # 2. SIP stack constructs + registration fails CLEANLY in sandbox
    try:
        conn = SIPConnection(user="check-dummy", domain="sip.linphone.org",
                             password="dummy-not-real", transport="tls",
                             audio_codecs=cfg.audio_codecs())
        report("SIPConnection constructs", True, f"aor={conn.aor}")
        try:
            await asyncio.wait_for(conn.connect(), timeout=25)
            report("registration fails cleanly in sandbox",
                   False, "connect() unexpectedly succeeded")
        except RegistrationError as e:
            report("registration fails cleanly in sandbox", True,
                   f"{type(e).__name__}: {str(e)[:80]}")
        except asyncio.TimeoutError:
            report("registration fails cleanly in sandbox", True,
                   "timed out with no response (also a clean failure)")
        except Exception as e:
            report("registration fails cleanly in sandbox", True,
                   f"{type(e).__name__}: {str(e)[:80]}")
        try:
            await asyncio.wait_for(conn.disconnect(), timeout=10)
        except Exception:
            pass
    except Exception as e:
        report("SIPConnection constructs", False, f"{e}")

    # 3. STT model pre-loads at startup + silence transcribes to
    # nothing (gate path). The preload timing is the point: on
    # 2026-11-29 the model loaded lazily 18.5 s into the call.
    try:
        import time as _time
        import numpy as _np
        stt = LocalWhisperSTT(
            model=cfg.get("WHISPER_MODEL", "tiny"),
            compute_type=cfg.get("WHISPER_COMPUTE_TYPE", "int8"))
        _secs = await stt.preload()
        report(f"faster-whisper {cfg.get('WHISPER_MODEL', 'tiny')} "
               f"pre-loads at startup",
               stt.is_loaded, f"ready in {_secs:.1f}s")
        silence = (_np.zeros(16000, dtype=_np.int16)).tobytes()
        frames = [f async for f in stt.run_stt(silence)]
        report("silence -> no transcript",
               frames == [], f"{len(frames)} frames")
    except Exception as e:
        report("STT preload + silence", False,
               f"{type(e).__name__}: {str(e)[:120]}")

    # 4. TTS dry-run: short text -> real PCM bytes out, using the
    # configured backend (edge on Azure, hatch here), falling back
    # to Piper when the configured backend is unreachable — the same
    # fallback warm-up uses, so the check proves what the bot will
    # actually speak with. On the Hatch VM the sandbox proxy blocks
    # Edge's websocket, so Edge fails here and Piper/Hatch answers;
    # on Azure Edge must answer (verified there, not here).
    try:
        from services import make_tts
        import os as _os
        for _backend in (cfg.get("TTS_BACKEND", "edge"), "piper",
                         "hatch"):
            if _backend == "hatch" and not _os.path.exists(
                    cfg.get("TTS_BIN", "/opt/hatch/bin/tts")):
                continue
            try:
                _cand = make_tts(cfg, backend=_backend)
                _n = 0
                async for fr in _cand.run_tts("Testing one two three.",
                                              "check"):
                    _n += len(fr.audio)
                if _n > 1000:
                    tts, tts_backend, nbytes = _cand, _backend, _n
                    break
            except Exception as _e:
                print(f"[INFO] TTS backend {_backend} failed in check: "
                      f"{type(_e).__name__}: {str(_e)[:80]}")
        report(f"TTS dry-run (backend {tts_backend or 'none'}, "
               f"PCM bytes out)", tts is not None,
               f"{nbytes if tts is not None else 0} bytes PCM")
    except Exception as e:
        report("TTS dry-run", False,
               f"{type(e).__name__}: {str(e)[:120]}")

    # 4b. TTS through the REAL Pipecat path: a TTSTextFrame sent
    # downstream through the service must come out as TTSAudioRawFrame
    # bytes. This is the exact path that failed on 2026-11-29 (audio
    # context never created -> "unable to append audio to context" ->
    # silence). run_tts() alone cannot prove it — the context is made
    # by the base class around run_tts.
    try:
        from pipecat.frames.frames import (TTSAudioRawFrame,
                                           TTSTextFrame)
        from pipecat.tests.utils import run_test
        tts2 = make_tts(cfg) if tts_backend is None else tts
        down, _up = await run_test(
            tts2,
            frames_to_send=[TTSTextFrame("Testing one two three.",
                                         text_type="sentence")])
        audio_bytes = sum(len(f.audio) for f in down
                          if isinstance(f, TTSAudioRawFrame))
        report(f"TTS pipeline dry-run ({tts_backend}, TTSTextFrame -> "
               f"audio frames)",
               audio_bytes > 1000, f"{audio_bytes} bytes audio out")
    except Exception as e:
        report("TTS pipeline dry-run", False,
               f"{type(e).__name__}: {str(e)[:120]}")

    # 5. LLM fallback chain: a REAL POST chat completion to EVERY
    # route (FreePi -> DeepAI -> 100milionseek -> FreeInference ->
    # Antseed). GET /v1/models alone is not proof — on 2026-11-29 the
    # LLM request went to a doubled path (.../chat/completions/chat/
    # completions -> 404) while /v1/models answered 200. Only a real
    # completion proves a route. The check passes if AT LEAST ONE
    # route works (that is the whole point of the chain); each down
    # route is INFO, not a failure. No keys are printed.
    try:
        routes = llm_chain.build_chain(cfg, BASE)
        print(f"[INFO] LLM chain: {len(routes)} routes — "
              + ", ".join(f"{r.name} ({r.model})" for r in routes))
        results = await llm_chain.probe_routes(routes)
        any_ok = False
        for route, route_ok, detail in results:
            print(f"[{'PASS' if route_ok else 'INFO'}] LLM route "
                  f"{route.name} ({route.model}) — {detail}")
            any_ok = any_ok or route_ok
        report("LLM chain: at least one route answers", any_ok,
               f"{sum(1 for _, o, _ in results if o)}/{len(results)} up")
    except Exception as e:
        report("LLM chain probe", False,
               f"{type(e).__name__}: {str(e)[:100]}")

    # 6. Bridge v1 files: shared memory loads, queue parses, and the
    # proactive window (08:00-24:00 IST) is enforced.
    try:
        shared = bridge.load_shared_memory(BASE)
        report("shared_memory.md loads", bool(shared),
               f"{len(shared)} chars")
        from datetime import datetime as _dt, timezone as _tz
        now = _dt(2026, 11, 30, 10, 0, tzinfo=_tz.utc)
        report("bridge parses 'call me in 2 minutes'",
               (bridge.parse_callback("call me in 2 minutes", now) or {})
               .get("type") == "callback")
        from zoneinfo import ZoneInfo as _ZI
        sched = bridge.load_proactive_schedule(BASE)
        ist = now.astimezone(_ZI("Asia/Kolkata"))
        report("proactive window blocks 03:00 IST",
               not bridge.in_proactive_window(
                   sched, ist.replace(hour=3, minute=0)))
        report("proactive window allows 10:00 IST",
               bridge.in_proactive_window(
                   sched, ist.replace(hour=10, minute=0)))
    except Exception as e:
        report("bridge files", False,
               f"{type(e).__name__}: {str(e)[:100]}")

    # 6b. System prompt proof (2026-11-30 02:22 IST fix): the bot
    # told Prateek "nothing about a neural network story shows up
    # in my notes" because BOTH the project card and shared_memory.md
    # predated Prediction Lab. Build the EXACT prompt _build_pipeline
    # builds (project card + shared memory + bridge card, listen AND
    # dial use the same builder) and prove the ML website is in it.
    try:
        msgs = live_context.build_messages("", [])
        _shared = bridge.load_shared_memory(BASE)
        if _shared:
            msgs.append({"role": "system",
                         "content": "Shared memory — up to date, "
                                    "read it, use it for 'what's on "
                                    "today' and for what Luffy already "
                                    "did:\n" + _shared})
        msgs.append({"role": "system",
                     "content": live_context.BRIDGE_CARD})
        prompt = "\n".join(m.get("content", "") for m in msgs
                           if isinstance(m, dict))
        report("system prompt contains 'Prediction Lab'",
               "Prediction Lab" in prompt)
        report("system prompt contains 'Neural Network'",
               "Neural Network" in prompt)
        report("system prompt contains the live Prediction Lab link",
               "prediction-lab-nf4qb3jzkuzncagtahlu5c" in prompt)
        # 6d. Chat -> call direction (2026-11-30 03:09 IST): the
        # tasks DeepSeek must know are the ones Prateek told CHAT
        # Muse. They live in the "Tasks from chat Muse" section of
        # shared_memory.md and must be in the prompt the bot gets.
        report("system prompt contains 'Tasks from chat Muse'",
               "Tasks from chat Muse" in prompt)
        report("system prompt contains a chat-told task",
               "Proactive call times" in prompt)
        print("[INFO] system prompt first lines:\n  " +
              "\n  ".join(prompt.splitlines()[:3]))
    except Exception as e:
        report("system prompt proof", False,
               f"{type(e).__name__}: {str(e)[:100]}")

    # 6c. Fillers are REMOVED (2026-11-30 02:22 IST, Prateek: "the
    # filler words sucks so remove it, normal itself is good").
    try:
        import llm_chain as _lc
        report("no filler list in llm_chain",
               not hasattr(_lc, "FILLERS"))
        report("no _push_filler on ChainedLLMService",
               not hasattr(_lc.ChainedLLMService, "_push_filler"))
        report("no _pick_filler on ChainedLLMService",
               not hasattr(_lc.ChainedLLMService, "_pick_filler"))
    except Exception as e:
        report("filler removal proof", False,
               f"{type(e).__name__}: {str(e)[:100]}")

    print("== check " + ("PASSED" if ok else "FAILED") + " ==")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--env", default=None,
                    help="env file (default: linphone.env next to script)")
    ap.add_argument("--dial", nargs="?", const="",
                    help="dial-out mode: ring Prateek's Linphone username "
                         "(default: PRATEEK_SIP_USER from config). "
                         "Only at an agreed test time.")
    ap.add_argument("--check", action="store_true",
                    help="local verification only: no dial, no real accounts")
    ap.add_argument("--debug-sip", action="store_true",
                    help="turn on baresip debug logging + full SIP trace "
                         "(also SIP_TRACE=1). Use when diagnosing a call "
                         "failure, e.g. the outbound ENOSYS [38].")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args()

    try:
        logging.basicConfig(level=args.log_level.upper())
        cfg = Config(Path(args.env) if args.env else None)
    except ValueError:
        print("Invalid log level or config text — use INFO and a UTF-8 env file.",
              file=sys.stderr)
        return 2
    except OSError:
        print("Cannot read the SIP config — check the env file path and permissions.",
              file=sys.stderr)
        return 2
    if not (args.debug_sip or cfg.get("SIP_TRACE") == "1"):
        logging.getLogger("baresip.native").addFilter(_codec_or_warning)

    if args.check:
        return asyncio.run(run_check(cfg))

    missing = cfg.missing()
    if missing:
        print(f"Missing config: {', '.join(missing)} — copy "
              f"config.example.env to linphone.env and fill it in "
              f"(passwords never go in chat).")
        return 2

    dial_target = None
    if args.dial is not None:
        dial_target = args.dial or cfg.get("PRATEEK_SIP_USER")
        print(f"Dial-out mode: will ring sip:{dial_target} once "
              f"registered. (Only run this at an agreed test time.)")
    else:
        print(f"Listen mode: registered as "
              f"{cfg.luffy_sip_uri}, answering only "
              f"{cfg.get('PRATEEK_SIP_USER')}. Ctrl-C to stop.")
    try:
        return asyncio.run(SipBot(cfg, dial_target,
                                  debug_sip=args.debug_sip).run())
    except KeyboardInterrupt:
        return 130
    except (OSError, UnicodeError):
        print("Startup could not read a file — check the config and model paths and permissions.",
              file=sys.stderr)
        return 2
    except ValueError:
        print("Startup settings are invalid — check the SIP and audio settings in linphone.env.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
