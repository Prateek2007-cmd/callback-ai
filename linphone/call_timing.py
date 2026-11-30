"""Observe the first response to each spoken turn without delaying any frames."""
from loguru import logger
from pipecat.frames.frames import (
    AggregatedTextFrame, LLMContextFrame, LLMTextFrame, TranscriptionFrame,
    TTSAudioRawFrame, TTSSpeakFrame, VADUserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver
from pipecat.processors.frame_processor import FrameDirection


class CallTiming(BaseObserver):
    def __init__(self, stt, llm, tts):
        super().__init__()
        self.stt, self.llm, self.tts = stt, llm, tts
        self.times = {}
        self.context_id = None
        self.turn = 0

    def finish(self):
        if not self.times:
            return

        def ms(start, end):
            if start not in self.times or end not in self.times:
                return "n/a"
            return str(round((self.times[end] - self.times[start]) / 1_000_000))

        logger.info("Turn {} latency stt_ms={} llm_ms={} tts_ms={}", self.turn,
                    ms("stop", "text"), ms("request", "token"), ms("synthesis", "audio"))
        self.times.clear()
        self.context_id = None

    async def on_push_frame(self, data):
        if data.direction != FrameDirection.DOWNSTREAM:
            return
        f, now = data.frame, data.timestamp
        if data.destination is self.stt and isinstance(f, VADUserStoppedSpeakingFrame):
            self.finish()
            self.turn += 1
            self.times["stop"] = now
        elif not self.times:
            return
        elif data.source is self.stt and isinstance(f, (TranscriptionFrame, TTSSpeakFrame)):
            self.times["text"] = now
        elif data.destination is self.llm and isinstance(f, LLMContextFrame):
            self.times["request"] = now
        elif data.source is self.llm and isinstance(f, LLMTextFrame) and f.text.strip():
            self.times.setdefault("token", now)
        if data.destination is self.tts and isinstance(f, (LLMTextFrame, TTSSpeakFrame)):
            if "text" in self.times and f.text.strip():
                self.times.setdefault("synthesis", now)
        elif data.source is self.tts and isinstance(f, AggregatedTextFrame):
            if "synthesis" in self.times and not self.context_id and f.will_be_spoken:
                self.context_id = f.context_id
        elif data.source is self.tts and isinstance(f, TTSAudioRawFrame):
            if self.context_id and self.context_id == f.context_id and f.audio:
                self.times["audio"] = now
                self.finish()
