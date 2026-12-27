"""The transcoder as the server's client presents it, with streams of its own
making: what it was asked to open is in ``opened``."""

import asyncio
from typing import Callable, Optional

from kalinka_plugin_sdk.transcoder import TranscodeOutput, TranscodeSource
from kalinka_server.stream_state import AudioFormatInfo, SignalPath, SignalStep


class FakeStream:
    media_type = "audio/flac"

    def __init__(self, number: int):
        self.port = 8010
        self.path = f"/stream/{number}"
        self.source_format = AudioFormatInfo(2822400, 2, 1, "DSD")
        self.output_format = AudioFormatInfo(176400, 2, 24)
        self.duration_ms = 200_000
        self.seek_history_frames = 0
        self.last_start_offset_ms: Optional[int] = 199_999
        self.signal_path = SignalPath([SignalStep("dsd_to_pcm", "DSD to PCM")], 0.3)
        self.failure: Optional[str] = None
        self.unreadable: Optional[Exception] = None
        self.closed = False
        self.offers = []
        self.boundaries = asyncio.Queue()

    async def offer(self, *args):
        self.offers.append(args)

    async def hold(self, paused):
        self.paused = paused

    async def opened(self) -> "FakeStream":
        if self.unreadable is not None:
            raise self.unreadable
        return self

    async def aclose(self) -> None:
        self.closed = True


class FakeTranscoder:
    audio_port = 8010

    def __init__(self):
        self.available = True
        self.opened: list[tuple[TranscodeSource, Optional[TranscodeOutput]]] = []
        self.streams: list[FakeStream] = []
        #: Raised in place of taking a track in, and in place of opening it.
        self.refusal: Optional[Exception] = None
        self.unreadable: Optional[Exception] = None
        self._observers: list[Callable[[], None]] = []

    def on_available_changed(self, callback: Callable[[], None]) -> None:
        self._observers.append(callback)

    def become(self, available: bool) -> None:
        self.available = available
        for observer in self._observers:
            observer()

    async def begin(self, source, output=TranscodeOutput(), *, playback=None) -> FakeStream:
        self.opened.append((source, output))
        if self.refusal is not None:
            raise self.refusal
        self.streams.append(FakeStream(len(self.streams)))
        self.streams[-1].unreadable = self.unreadable
        self.streams[-1].playback = playback
        return self.streams[-1]
