"""LLM fallback chain for the Linphone call bot (v1, 2026-11-30).

Prateek's question: "what if DeepSeek is down / FreePi stops giving
DeepSeek free?" — answer: the bot no longer depends on one route.
It tries, in order, per turn:

  1. freepi        FreePi proxy -> DeepSeek v4.1 Flash (real v4.1)
                   via the Azure 18452 tunnel to Hatch. No key needed.
  2. deepai        DeepAI gateway -> DeepSeek v4.1 Flash (real v4.1,
                   fingerprinted 0.9997) via the Azure 18453 tunnel
                   to Hatch. No key needed (gateway injects it).
  3. hms           100milionseek -> deepseek-v4.1-flash-free (real
                   v4.1, fingerprinted 0.89). Direct HTTPS, key in
                   llm-keys.env. Free tier 100M tok/day, 5 req/min.
  4. freeinference  FreeInference -> deepseek-v4-flash (v4, NOT v4.1,
                   1M ctx). Direct HTTPS, key in llm-keys.env.
  5. antseed       Antseed gateway -> deepseek-v4-1-flash (peer
                   network; the answering peer may differ). Direct
                   HTTPS to prateek-antseed.duckdns.org, key in
                   llm-keys.env.

Deliberately NOT in the chain: CoArena and OrcaRouter. Their keys
live only in Muse's registered connection store (surrogate) — there
is no key file on this VM or on Azure, so a bot process cannot call
them. If a key file for either ever exists, add a route here the
same way as hms/freeinference.

Keys: loaded from llm-keys.env next to the bot (0600 on Azure), or
from ~/workspace/orchestrator/gateway-credentials on the Hatch VM.
NEVER printed, never logged, never copied into any other file.
Only the route NAME and the HTTP status are ever logged.

If EVERY route fails on a turn, the bot does NOT pretend: it speaks
BRAIN_DOWN_REPLY in-call ("My brain is down right now..."), queues
the user's last turn as a task (source "call-brain-down") so the chat
agent picks it up, and keeps the call open — the next turn retries
the chain from route 1.

Running WITHOUT Muse: the freepi / deepai routes below are the author's
own free gateways and need his tunnels — strangers cannot use them.
Anyone else runs the bot with ONE generic OpenAI-compatible route:
set OPENAI_API_KEY + OPENAI_BASE_URL + OPENAI_MODEL (in llm-keys.env
or the environment) and the "openai" route is tried FIRST. That is the
only route a fresh install needs: Groq, OpenAI, or any OpenAI-compatible
endpoint works. The "chat agent does the work" half of the bridge is
also optional — task_queue.jsonl is a plain file; any program (or a
human) can read it and do the work, then queue a call-back.
"""
import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionChunk
from openai.types.chat.chat_completion_chunk import (
    Choice as ChunkChoice, ChoiceDelta)
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.utils.types import assert_given

logger = logging.getLogger(__name__)

BRAIN_DOWN_REPLY = (
    "My brain is down right now — I can't reach any of my models. "
    "I've saved what you said, and Luffy will ring you back when "
    "it's fixed.")

# Thinking fillers — REMOVED 2026-11-30 02:22 IST (Prateek: "the
# filler words sucks so remove it, normal itself is good"). No
# "U-mmmm…", no "Hmm, let me think…", no "Yeah, one sec…" — the
# bot is silent while it thinks, like a normal call. There is no
# filler code left in this module: no FILLERS list, no _pick_filler,
# no _push_filler, and get_chat_completions never pushes a frame
# before the LLM answers. (Tests assert this stays removed.)


# Per-route create() timeout: a dead route must fail fast so the
# next route gets a chance inside one call turn.
ROUTE_TIMEOUT_S = 25.0


@dataclass
class LLMRoute:
    name: str
    base_url: str
    model: str
    api_key: str = "luffy-local"
    headers: dict = field(default_factory=dict)
    is_v41: bool = True
    note: str = ""


def load_keys(base: Path) -> dict:
    """KEY=VALUE pairs from llm-keys.env, else the orchestrator's
    gateway-credentials (Hatch only). Missing file -> {}. Values are
    never logged or printed by anything in this module."""
    candidates = []
    import os
    if os.environ.get("LLM_KEYS_FILE"):
        candidates.append(Path(os.environ["LLM_KEYS_FILE"]))
    candidates.append(Path(base) / "llm-keys.env")
    candidates.append(Path.home() / "workspace" / "orchestrator"
                      / "gateway-credentials")
    for p in candidates:
        if p.is_file():
            out = {}
            for ln in p.read_text().splitlines():
                if "=" in ln and not ln.strip().startswith("#"):
                    k, v = ln.split("=", 1)
                    out[k.strip()] = v.strip()
            return out
    return {}


def build_chain(cfg, base: Path) -> list:
    """Ordered routes for this host. Routes whose key is missing are
    skipped (logged by name only) — a missing key breaks one route,
    never the chain."""
    keys = load_keys(base)
    routes = []
    # Generic route FIRST: any OpenAI-compatible endpoint. This is the
    # only route a fresh install needs — no Muse, no tunnels, no
    # author-specific gateways. Set in llm-keys.env or the environment:
    #   OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL
    # (e.g. Groq: https://api.groq.com/openai/v1 + llama-3.3-70b-versatile)
    if keys.get("OPENAI_API_KEY"):
        routes.append(LLMRoute(
            "openai", keys.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            keys.get("OPENAI_MODEL", "gpt-4o-mini"), keys["OPENAI_API_KEY"],
            note="Generic OpenAI-compatible route — works without Muse"))
    routes += [
        LLMRoute("freepi", cfg.freepi_base_url(),
                 cfg.get("FREEPI_MODEL", "deepseek-v4.1-flash"),
                 note="FreePi proxy, real v4.1, no key"),
        LLMRoute("deepai",
                 cfg.get("DEEPAI_URL", "http://127.0.0.1:10087/v1"),
                 "deepseek-v4.1-flash",
                 note="DeepAI gateway, real v4.1, no key"),
    ]
    if keys.get("HMS_API_KEY"):
        routes.append(LLMRoute(
            "hms", "https://100milionseek.top/v1",
            "deepseek-v4.1-flash-free", keys["HMS_API_KEY"],
            {"User-Agent": "muse-orchestrator/1.0"},
            note="100milionseek, real v4.1, 100M tok/day"))
    else:
        logger.warning("LLM chain: HMS_API_KEY missing — hms route skipped")
    if keys.get("FREEINFERENCE_API_KEY"):
        routes.append(LLMRoute(
            "freeinference", "https://freeinference.org/v1",
            "deepseek-v4-flash", keys["FREEINFERENCE_API_KEY"],
            {"User-Agent": "muse-orchestrator/1.0"},
            is_v41=False,
            note="FreeInference, v4 (not v4.1), 1M ctx"))
    else:
        logger.warning("LLM chain: FREEINFERENCE_API_KEY missing — "
                       "freeinference route skipped")
    if keys.get("API_KEY"):
        routes.append(LLMRoute(
            "antseed", "https://prateek-antseed.duckdns.org/v1",
            "deepseek-v4-1-flash", keys["API_KEY"],
            note="Antseed peer gateway, model may vary by peer"))
    else:
        logger.warning("LLM chain: API_KEY missing — antseed route skipped")
    return routes


async def probe_routes(routes: list, timeout: float = 20.0) -> list:
    """POST a tiny completion to each route. Returns a list of
    (route, ok, detail) — detail is HTTP status / answered model /
    error type, never a key. Used by warm-up and --check."""
    results = []
    for route in routes:
        try:
            async with aiohttp.ClientSession(trust_env=True) as s:
                async with s.post(
                        route.base_url.rstrip("/") + "/chat/completions",
                        json={"model": route.model,
                              "messages": [{"role": "user",
                                            "content": "Reply with just: ok"}],
                              "max_tokens": 40, "stream": False},
                        headers={"Authorization": f"Bearer {route.api_key}",
                                 **route.headers},
                        timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                    body = await r.json() if r.status == 200 else {}
                    msg = (body.get("choices", [{}])[0]
                           .get("message", {})) if body else {}
                    reply = (msg.get("content") or
                             msg.get("reasoning_content") or "")
                    answered = body.get("model", "?") if body else "?"
                    ok = r.status == 200 and bool(str(reply).strip())
                    results.append((route, ok,
                                    f"HTTP {r.status}, answered-by "
                                    f"{answered}, reply "
                                    f"{str(reply).strip()[:20]!r}"))
        except Exception as e:
            results.append((route, False,
                            f"{type(e).__name__}: {str(e)[:80]}"))
    return results


class ChainedLLMService(OpenAILLMService):
    """OpenAI-compatible LLM service that tries several free routes
    in order, per turn, and speaks a brain-down message if all fail.

    The first route is also the base client's route (so Pipecat's
    metrics / summary paths have a client); get_chat_completions
    and run_inference both walk the whole chain.
    """

    def __init__(self, routes: list, base_dir: Path, **kwargs):
        if not routes:
            raise ValueError("LLM chain is empty — no route to try")
        self.routes = routes
        self.base_dir = Path(base_dir)
        self.active_route = routes[0].name
        self.brain_down = False
        self._queued_brain_down: set = set()
        # Live in-call writing (2026-11-30 03:08 IST): user turns
        # already written to memory during this call, so each turn
        # is recorded once, not once per retry.
        self._live_written: set = set()
        first = routes[0]
        super().__init__(
            base_url=first.base_url, api_key=first.api_key,
            default_headers=first.headers or None, **kwargs)
        # One client per route (each with its own base URL / key).
        # NOTE: BaseOpenAILLMService.create_client() does NOT forward
        # extra kwargs to AsyncOpenAI, so a timeout here would be
        # silently dropped — the per-route bound is the asyncio
        # .wait_for() around create() in get_chat_completions.
        self._route_clients = {}
        for route in routes:
            self._route_clients[route.name] = self.create_client(
                api_key=route.api_key, base_url=route.base_url,
                default_headers=route.headers or None)

    def _fallback_chunk(self):
        """A single streaming chunk carrying the brain-down message,
        so it flows through the normal pipeline and gets spoken."""
        return ChatCompletionChunk(
            id="brain-down",
            choices=[ChunkChoice(
                delta=ChoiceDelta(content=BRAIN_DOWN_REPLY,
                                  role="assistant"),
                finish_reason="stop", index=0)],
            created=int(time.time()), model="fallback",
            object="chat.completion.chunk")

    async def _fallback_stream(self):
        yield self._fallback_chunk()

    def _queue_brain_down_task(self, context):
        """Save the user's last turn so Muse in chat can pick it up.
        Once per distinct text per process — a dead brain must not
        spam the queue every turn."""
        try:
            import bridge
            msgs = context.get_messages() if hasattr(context, "get_messages") \
                else getattr(context, "messages", [])
            user_turns = [m.get("content", "") for m in msgs
                          if isinstance(m, dict)
                          and m.get("role") == "user"
                          and isinstance(m.get("content"), str)]
            last = (user_turns[-1] if user_turns else "").strip()
            if last and last not in self._queued_brain_down:
                self._queued_brain_down.add(last)
                bridge.queue_task(self.base_dir, {
                    "type": "task", "text": last, "status": "queued",
                    "source": "call-brain-down"})
                logger.warning("LLM chain: all routes down — queued "
                               "caller's turn for chat Muse")
        except Exception as e:
            logger.error(f"LLM chain: could not queue brain-down task: {e}")

    def _record_live_turn(self, context):
        """Live in-call writing (2026-11-30 03:08 IST, Prateek: "in
        the call itself"): after the LLM has processed a user turn,
        write that turn to shared_memory.md / task_queue.jsonl
        straight away, marked PROVISIONAL — the watcher can see it
        while the call is still live. Never raises: a failed write
        must never break the reply. Only the post-call hook
        promotes provisional items to final."""
        try:
            import bridge
            from datetime import datetime
            from zoneinfo import ZoneInfo
            msgs = context.get_messages() if hasattr(
                context, "get_messages") else getattr(
                context, "messages", [])
            user_turns = [m.get("content", "") for m in msgs
                          if isinstance(m, dict)
                          and m.get("role") == "user"
                          and isinstance(m.get("content"), str)]
            last = (user_turns[-1] if user_turns else "").strip()
            if not last or last in self._live_written:
                return
            self._live_written.add(last)
            when = datetime.now(ZoneInfo("Asia/Kolkata")).strftime(
                "%Y-%m-%d %H:%M IST")
            bridge.record_live_turn(self.base_dir, last, when)
            logger.info("LLM chain: live turn written (provisional)")
        except Exception as e:
            logger.error(f"LLM chain: live turn write failed: {e}")

    async def get_chat_completions(self, context):
        # No thinking filler (removed 2026-11-30 02:22 IST at
        # Prateek's word — "normal itself is good"). Silence while
        # the model thinks, then the real reply.
        adapter = self.get_llm_adapter()
        params_from_context = await adapter.get_llm_invocation_params(
            context,
            system_instruction=assert_given(self._settings.system_instruction),
            convert_developer_to_user=not self.supports_developer_role,
        )
        params = self.build_chat_completion_params(params_from_context)
        last_err = None
        for route in self.routes:
            try:
                p = dict(params)
                p["model"] = route.model
                client = self._route_clients[route.name]
                chunks = await asyncio.wait_for(
                    client.chat.completions.create(**p),
                    timeout=ROUTE_TIMEOUT_S)
                if route.name != self.active_route:
                    logger.info(f"LLM chain: now answering via "
                                f"{route.name} ({route.model})")
                self.active_route = route.name
                self.brain_down = False
                # The turn is processed — write it live, provisional.
                self._record_live_turn(context)
                return chunks
            except Exception as e:
                last_err = f"{type(e).__name__}: {str(e)[:100]}"
                logger.warning(f"LLM chain: route {route.name} failed "
                               f"({last_err}) — trying next")
        logger.error(f"LLM chain: ALL {len(self.routes)} routes failed "
                     f"(last: {last_err}) — speaking brain-down message")
        self.brain_down = True
        self._queue_brain_down_task(context)
        # Even with no brain, the turn was heard — write it live.
        self._record_live_turn(context)
        return self._fallback_stream()

    async def run_inference(self, context, max_tokens=None,
                            system_instruction=None, response_schema=None):
        """One-shot inference (used by Pipecat for summaries) — same
        chain, non-streaming. Returns None if every route fails."""
        adapter = self.get_llm_adapter()
        invocation = await adapter.get_llm_invocation_params(
            context,
            system_instruction=system_instruction or assert_given(
                self._settings.system_instruction),
            convert_developer_to_user=not self.supports_developer_role,
        )
        params = self.build_chat_completion_params(invocation)
        params["stream"] = False
        params.pop("stream_options", None)
        if max_tokens is not None:
            params["max_completion_tokens"] = max_tokens
        for route in self.routes:
            try:
                p = dict(params)
                p["model"] = route.model
                client = self._route_clients[route.name]
                resp = await asyncio.wait_for(
                    client.chat.completions.create(**p),
                    timeout=ROUTE_TIMEOUT_S)
                msg = resp.choices[0].message
                return msg.content or getattr(msg, "reasoning_content",
                                              None)
            except Exception as e:
                logger.warning(f"LLM chain run_inference: route "
                               f"{route.name} failed "
                               f"({type(e).__name__}) — trying next")
        logger.error("LLM chain run_inference: all routes failed")
        return None
