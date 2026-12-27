"""The queue's bounded view of a single sequential HTTP response."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import logging
from typing import Callable, Optional

from kalinka_plugin_sdk.inputmodule import TrackSource
from kalinka_plugin_sdk.transcoder import TranscodeSource

from .stream_state import new_stream_id
from .transcoder_client import describe_source
from .transcoder_proto import transcoder_pb2 as pb

logger = logging.getLogger(__name__.split(".")[-1])

_WINDOW = 16
_MAX_FUTURE = 256
_RESERVE_MS = 40
_MAX_PREDECESSORS = 256
_HISTORY_BYTES = 48 * 1024


@dataclass
class Item:
    """A logical occurrence. Its reader can survive several such items."""

    id: int
    source: TrackSource = field(repr=False)
    track: object = field(default=None, repr=False)
    begin: int = 0
    duration: Optional[int] = None
    located: Optional[TranscodeSource] = field(default=None, repr=False)
    input_frame: int = 0
    index: Optional[int] = None
    last_start_offset_ms: Optional[int] = None


class MusicRun:
    """One generation. Only the renderer cursor commits an item to the queue."""

    def __init__(self, item: Item, offset: int, session: int, token: int):
        self.current = item
        self.offset = offset
        self.token = token
        self.descriptor = pb.Playback(session=session, generation=token + 1, occurrence=item.id + 1)
        self.stream = None
        self.rate = 0
        self.frame = 0
        self.future: deque[Item] = deque()
        self._listener: Optional[asyncio.Task] = None
        self._supplier: Optional[asyncio.Task] = None
        self._offered: Optional[Item] = None
        self._outstanding = False
        self._editing = False
        self._held = False
        self._full = False
        self.ended = False
        self.deferred_finish: Optional[dict] = None
        self._deadline: Optional[asyncio.TimerHandle] = None
        self._closed = False
        self._revision = 0
        self.history: deque[pb.Predecessor] = deque()
        self._history_frames = 0
        self._history_bytes = 0
        self._paused = False
        self._fallback = False
        self._resolve = None
        self._changed = None
        self.rebuild = False

    @property
    def joining(self) -> bool:
        return not self._fallback or bool(self.future)

    def start(self, route, resolve, changed: Callable[[], None]) -> None:
        self.current.located = route.located
        self._resolve = resolve
        self._changed = changed
        self._listener = asyncio.create_task(self._listen(route))

    def revise(self) -> bool:
        """False when the reader may already hold audio from the old choice."""
        if self.future or self.ended or self._closed:
            return False
        if self.stream is not None:
            self._editing = self._outstanding
            self._fallback = False
            self._request(self.current)
        return True

    def _request(self, last: Item) -> None:
        if self._supplier:
            self._supplier.cancel()
        self._revision += 1
        self._supplier = asyncio.create_task(self._supply(last, self._revision))

    async def hold(self, paused: bool) -> None:
        self._paused = paused
        await self._update_hold()

    async def _update_hold(self) -> None:
        hold = self._paused or self._editing or self._full
        if not self._closed and self.stream is not None and hold != self._held:
            self._held = hold
            await self.stream.hold(hold)

    def defer_finish(self, snapshot: dict) -> None:
        """The renderer and the boundary map arrive over different connections."""
        if self.deferred_finish is None:
            self.deferred_finish = snapshot.copy()
            self._deadline = asyncio.get_running_loop().call_later(
                2, self._failed, TimeoutError("Missing final boundary")
            )

    def take_finish(self) -> Optional[dict]:
        if self._deadline:
            self._deadline.cancel()
        snapshot, self.deferred_finish = self.deferred_finish, None
        return snapshot

    def close(self) -> None:
        self.take_finish()
        self._closed = True
        self._resolve = self._changed = None
        for task in (self._listener, self._supplier):
            if task:
                task.cancel()

    async def _supply(self, last: Item, revision: int) -> None:
        try:
            await self._update_hold()
            try:
                async with asyncio.timeout(15):
                    item = await self._resolve(last) if len(self.future) < _MAX_FUTURE else None
            except Exception as error:
                logger.warning("Successor resolution failed (%s)", type(error).__name__)
                item = None
            if self._closed or revision != self._revision:
                return
            self._offered = item
            self._outstanding = True
            await self.stream.offer(
                last.id + 1,
                revision,
                item.id + 1 if item else 0,
                item.located if item else None,
            )
            if self._closed or revision != self._revision:
                return
            self._editing = False
            await self._update_hold()
            if item is None and not self._closed:
                self._fallback = True
                self._changed()
        except Exception as error:
            self._failed(error)

    async def _listen(self, route) -> None:
        try:
            stream = self.stream = await route.opened()
            if stream is None:
                return
            self.rate = stream.output_format.sample_rate
            self._history_frames = stream.seek_history_frames
            self.current.last_start_offset_ms = stream.last_start_offset_ms
            if self.current.duration is None and stream.duration_ms is not None:
                self.current.duration = stream.duration_ms + self.offset
            last = self.current
            self._request(last)
            while not self._closed:
                event = await stream.boundaries.get()
                if self._closed:
                    return
                if event is None:
                    self.ended = True
                    self._changed()
                    return
                if event.after != last.id + 1 or event.revision != self._revision:
                    self.rebuild = True
                    self._supplier.cancel()
                    self._changed()
                    return
                self._outstanding = False
                item = self._offered
                if item is None or event.occurrence != item.id + 1 or event.error:
                    self.ended = True
                    if not self._fallback or self.deferred_finish:
                        self._fallback = True
                        self._changed()
                    return
                item.begin = event.frame
                item.input_frame = event.input_frame
                if event.HasField("last_start_offset_ms"):
                    item.last_start_offset_ms = event.last_start_offset_ms
                if event.HasField("duration_ms"):
                    item.duration = event.duration_ms
                self.future.append(item)
                last = item
                # A count alone can stall a renderer before it has its startup reserve.
                reserve = _WINDOW * _RESERVE_MS * self.rate // 1000
                if len(self.future) >= _WINDOW and item.begin - self.frame >= reserve:
                    self._full = True
                    await self._update_hold()
                else:
                    self._request(last)
                self._changed()
        except Exception as error:
            self._failed(error)

    def _failed(self, error: Exception) -> None:
        logger.warning("Continuous playback control failed (%s)", type(error).__name__)
        if not self._closed:
            self.ended = self._fallback = True
            self._changed()

    def _remember(self, successor: Item) -> None:
        if self.current.input_frame >= successor.input_frame:
            return
        previous = pb.Predecessor(begin=self.current.input_frame)
        describe_source(self.current.located, previous.source)
        self.history.append(previous)
        self._history_bytes += previous.ByteSize()
        earliest = successor.input_frame - self._history_frames
        while self.history and (
            len(self.history) > _MAX_PREDECESSORS
            or self._history_bytes > _HISTORY_BYTES
            or (len(self.history) > 1 and self.history[1].begin <= earliest)
        ):
            self._history_bytes -= self.history.popleft().ByteSize()

    def covers_seek(self, position_ms: int) -> bool:
        first = self.history[0].begin if self.history else self.current.input_frame
        if not first or self.current.input_frame - first >= self._history_frames:
            return True
        source = self.stream.source_format if self.stream else None
        if source is None:
            return False
        rate = source.sample_rate // (8 if source.bits_per_sample == 1 else 1)
        return self.current.input_frame - first + position_ms * rate // 1000 >= self._history_frames

    def advance(self, frame: int):
        self.frame = max(self.frame, frame)
        while self.future and self.future[0].begin <= self.frame:
            self._remember(self.future[0])
            self.current = self.future.popleft()
            self.offset = 0
            if self._full and not self.ended:
                self._full = False
                self._request(self.current if not self.future else self.future[-1])
            yield self.current

    def relative_ms(self) -> int:
        return (
            self.offset + (self.frame - self.current.begin) * 1000 // self.rate
            if self.rate
            else self.offset
        )

    def replacement(self, position: int) -> MusicRun:
        item = self.current
        run = MusicRun(
            Item(
                item.id,
                item.source,
                item.track,
                duration=item.duration,
                located=item.located,
                input_frame=item.input_frame,
                index=item.index,
                last_start_offset_ms=item.last_start_offset_ms,
            ),
            position,
            self.descriptor.session,
            new_stream_id(),
        )
        run.history.extend(self.history)
        run._history_frames = self._history_frames
        run._history_bytes = self._history_bytes
        run.descriptor.input_frame = item.input_frame
        run.descriptor.history.extend(self.history)
        return run
