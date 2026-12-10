"""The level of what plays, passed on to the clients that draw meters with it.

A renderer measures only while asked, and is asked only while a client
watches: the first client on /meter/ws has the session playback comes out of
measure, the last one to leave stops it. A client that opens it with
?spectrum=1 wants the spectrum too, which the renderer measures while any such
client watches. Levels go out as the renderer sent them, one serialized
kalinka.renderer.v1.Levels per binary frame, the same to every client. A text
frame {"metering": bool, "spectrum": bool} says whether the renderer playback
comes out of can measure the levels, and the spectrum: first, and again
whenever that changes. A client too slow for the levels loses the oldest of
them, never the latest status. A session is asked only once it is active, and
one whose link drops misses what it is asked meanwhile, so it is asked again
once its link is back.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from typing import Any, Optional, Union

from fastapi import WebSocket

from .renderer_registry import RendererRegistry
from .renderer_sessions import (
    PlaybackSession,
    SessionNotActive,
    SessionPool,
    SessionState,
)
from .tasks import detach

logger = logging.getLogger(__name__.split(".")[-1])

# About a second of Levels: a client further behind loses the oldest.
_BACKLOG = 25

Frame = Union[bytes, str]


def _status(metering: bool, spectrum: bool) -> str:
    return json.dumps({"metering": metering, "spectrum": spectrum})


class _Watcher:
    """One client's socket, whether it wants the spectrum, and the frames still
    to go out on it, in order: at most _BACKLOG Levels, the oldest shed first,
    and the latest status, which is never shed."""

    def __init__(self, websocket: WebSocket, spectrum: bool):
        self.websocket = websocket
        self.spectrum = spectrum
        self._frames: deque[Frame] = deque()
        #: How many of _frames are Levels.
        self._levels = 0
        self._offered = asyncio.Event()

    def offer(self, frame: Frame) -> None:
        if isinstance(frame, str):
            # A status not yet sent is out of date once another follows it.
            self._frames = deque(f for f in self._frames if isinstance(f, bytes))
        else:
            if self._levels == _BACKLOG:
                self._shed_oldest_levels()
            self._levels += 1
        self._frames.append(frame)
        self._offered.set()

    def _shed_oldest_levels(self) -> None:
        for at, frame in enumerate(self._frames):
            if isinstance(frame, bytes):
                del self._frames[at]
                self._levels -= 1
                return

    async def send(self) -> None:
        while True:
            while not self._frames:
                self._offered.clear()
                await self._offered.wait()
            frame = self._frames.popleft()
            if isinstance(frame, bytes):
                self._levels -= 1
                await self.websocket.send_bytes(frame)
            else:
                await self.websocket.send_text(frame)


class LevelRelay:
    """Asks the renderer playback comes out of for levels while any client
    watches, and hands each client what it sends.

    It follows the registry, which says when the renderer playback comes out
    of, or what that can measure, may have changed; a session opening for it
    is noticed here.

    @note Runs on the event loop; nothing blocks.
    """

    def __init__(self, registry: RendererRegistry, pool: SessionPool):
        self._registry = registry
        self._pool = pool
        self._watchers: set[_Watcher] = set()
        self._metered: Optional[PlaybackSession] = None
        #: Whether _metered was asked for the spectrum.
        self._spectrum = False
        #: What the renderer playback comes out of can measure: the levels,
        #: and the spectrum.
        self._status = (False, False)
        pool.add_open_hook(self._adopt)
        registry.add_observer(self.follow)

    @property
    def watched(self) -> bool:
        return bool(self._watchers)

    def _adopt(self, session: PlaybackSession) -> None:
        session.on_levels(self._relay)
        session.on_resumed(self._resumed)
        self.follow()

    def _resumed(self, session: PlaybackSession) -> None:
        """Back from a dropped link, the renderer measures as it was last
        told before the drop: tell it again what it should, unless follow()
        just has."""
        metered = self._metered
        self.follow()
        if session is self._metered:
            if metered is session:
                detach(self._ask(session, True, self._spectrum))
        elif metered is not session and self._measures(session.renderer_id)[0]:
            detach(self._ask(session, False, False))

    def _measures(self, renderer_id: Optional[str]) -> tuple[bool, bool]:
        record = self._registry.get(renderer_id) if renderer_id else None
        capabilities = record.capabilities if record is not None else None
        if capabilities is None or not capabilities.levels:
            return (False, False)
        return (True, capabilities.spectrum)

    def follow(self) -> None:
        """Meter the session playback comes out of now, if anyone watches,
        with the spectrum if any of them wants it."""
        serving = self._registry.serving_id()
        status = self._measures(serving)
        if status != self._status:
            self._status = status
            self._broadcast(_status(*status))
        metering, spectrum = status
        session = self._pool.get(serving) if serving is not None else None
        # One still opening, or whose link is down, cannot be told: once it
        # is active, _adopt() or _resumed() follows again.
        target = (
            session
            if session is not None
            and session.state is SessionState.ACTIVE
            and metering
            and self._watchers
            else None
        )
        wanted = (
            target is not None
            and spectrum
            and any(watcher.spectrum for watcher in self._watchers)
        )
        if target is self._metered and wanted == self._spectrum:
            return
        if self._metered is not None and self._metered is not target:
            detach(self._ask(self._metered, False, False))
        self._metered = target
        self._spectrum = wanted
        if target is not None:
            detach(self._ask(target, True, wanted))

    async def _ask(
        self, session: PlaybackSession, enabled: bool, spectrum: bool
    ) -> None:
        try:
            await session.meter_levels(enabled, spectrum)
        except (SessionNotActive, asyncio.TimeoutError) as exc:
            logger.debug(
                "Could not turn metering %s on %s: %s",
                "on" if enabled else "off",
                session.renderer_id,
                exc,
            )

    def _relay(self, session: PlaybackSession, levels: Any) -> None:
        if session is not self._metered or not self._watchers:
            return
        frame = levels.SerializeToString()
        for watcher in self._watchers:
            watcher.offer(frame)

    def _broadcast(self, frame: Frame) -> None:
        for watcher in self._watchers:
            watcher.offer(frame)

    async def serve(self, websocket: WebSocket) -> None:
        """One client on /meter/ws, for as long as it stays."""
        await websocket.accept()
        watcher = _Watcher(websocket, websocket.query_params.get("spectrum") == "1")
        # Brings those already watching up to date, so the newcomer's first
        # frame is what they all were told last.
        self.follow()
        watcher.offer(_status(*self._status))
        self._watchers.add(watcher)
        self.follow()
        sender = asyncio.create_task(watcher.send())
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
        finally:
            self._watchers.discard(watcher)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            self.follow()
