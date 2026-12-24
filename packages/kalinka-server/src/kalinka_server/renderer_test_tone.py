"""The speaker test: a short tone played through a renderer.

The tone is a FLAC file the server ships and hosts under :data:`TONE_ROUTE`;
the renderer fetches and decodes it like any other source, so this module is
only about who holds the renderer while it sounds.

The tone gets its own session rather than borrowing the play queue's. Sharing
one would feed the tone's own SOURCE_CHANGED and FINISHED back into the queue,
which reads them as its track ending and advances the list. So playback on the
target renderer is stopped first, deliberately and visibly, and the tone's
session is closed as soon as the tone ends — the queue can claim the renderer
again straight after.

Clients can request the right channel while the amplifier is still waking.
Queue it behind the left channel so the renderer plays both in full.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from .netutils import server_base_url
from .renderer_registry import RendererRegistry
from .renderer_sessions import (
    CloseReason,
    PlaybackSession,
    SessionPool,
    SessionState,
)
from .renderer_state import StateChange
from .stream_state import AudioGraphNodeState, from_snapshot
from .tasks import detach

logger = logging.getLogger(__name__.split(".")[-1])

TONE_FREQUENCY_HZ = 440
# The length of the shipped files (scripts/make_test_tones.sh).
TONE_DURATION_MS = 3000
CHANNELS = ("left", "right", "both")

TONE_DIR = Path(__file__).resolve().parent / "assets" / "tones"
TONE_ROUTE = "/server/tones"
TONE_MOUNT_NAME = "test-tones"
TONE_MIME_TYPE = "audio/flac"

# Backstop for a renderer that never reports the end of the tone; the session
# is normally closed by the FINISHED that follows it.
_HOLD_S = TONE_DURATION_MS / 1000 + 2.0

_DONE_STATES = (
    AudioGraphNodeState.FINISHED,
    AudioGraphNodeState.STOPPED,
    AudioGraphNodeState.ERROR,
)


def tone_channel(requested: str) -> str:
    """The channel a caller asked for, or `both` when it is not one we serve."""
    channel = requested.lower()
    return channel if channel in CHANNELS else "both"


def tone_filename(channel: str) -> str:
    """The shipped file for a channel, relative to :data:`TONE_ROUTE`."""
    return f"{channel}.flac"


def tone_url(server_addr: tuple[str, int], channel: str) -> str:
    """Where a renderer fetches the tone; `server_addr` is the server address
    that renderer dialed to register (RendererRecord.server_addr)."""
    return f"{server_base_url(server_addr)}{TONE_ROUTE}/{tone_filename(channel)}"


def tone_uri(channel: str) -> str:
    """The renderer's in-process generator. Nothing sends it now; it is kept
    while renderers still accept it."""
    return (
        f"tone://{channel}?freq={TONE_FREQUENCY_HZ}"
        f"&duration_ms={TONE_DURATION_MS}"
    )


class TonePlayer:
    """Plays test tones on renderers, one session at a time.

    `release_playback` asks whoever is playing to give a renderer up and
    returns once it has.
    """

    def __init__(
        self,
        registry: RendererRegistry,
        pool: SessionPool,
        release_playback: Callable[[str], Awaitable[Any]],
        *,
        prepare_output: Optional[Callable[[PlaybackSession], Awaitable[None]]] = None,
        hold_s: float = _HOLD_S,
    ):
        self._registry = registry
        self._pool = pool
        self._release_playback = release_playback
        self._prepare_output = prepare_output
        self._hold_s = hold_s
        self._play_lock = asyncio.Lock()
        self._session: Optional[PlaybackSession] = None
        self._last_channel: Optional[str] = None
        self._release_task: Optional[asyncio.Task] = None

    async def play(self, renderer_id: str, channel: str, source_url: str) -> None:
        """Sound one channel on this renderer, stopping playback if it holds it.

        `source_url` is absolute: the caller resolves it, so it names an address
        this server is known to answer on.

        Raises what claiming a renderer raises: RendererUnavailable when it is
        not connected, RendererBusy when another Core has it, SessionOpenFailed
        or asyncio.TimeoutError when it does not answer.
        """
        # A second channel can arrive while the first is still waking the amp.
        async with self._play_lock:
            await self._release_playback(renderer_id)
            session = await self._session_for(renderer_id)
            try:
                if session is not self._session:
                    self._session = session
                    if self._prepare_output is not None:
                        await self._prepare_output(session)
                queued = self._last_channel == "left" and channel == "right"
                self._last_channel = channel
                send = session.enqueue_source if queued else session.set_source
                await send(source_url, mime_type=TONE_MIME_TYPE, source_token=channel)
            except BaseException:
                await session.close()
                raise
            if session is self._session:
                self._arm_release(queued)
        logger.info("Test tone (%s) on renderer %s", channel, renderer_id)

    async def shutdown(self) -> None:
        self._cancel_release()
        await self._close()

    async def _session_for(self, renderer_id: str) -> PlaybackSession:
        session = self._session
        if (
            session is not None
            and session.renderer_id == renderer_id
            and session.state is SessionState.ACTIVE
            and self._last_channel is not None
        ):
            return session
        # A tone still sounding on a different renderer, or a session that has
        # since been closed under us.
        await self._close()
        session = await self._pool.open(renderer_id, announce=False)
        session.on_state(self._on_state)
        session.on_closed(self._on_closed)
        return session

    async def _close(self) -> None:
        self._cancel_release()
        self._last_channel = None
        session, self._session = self._session, None
        if session is not None and session.state is not SessionState.CLOSED:
            await session.close(CloseReason.CLOSED_BY_SERVER)

    def _on_state(
        self, session: PlaybackSession, change: StateChange, snapshot: dict
    ) -> None:
        if session is not self._session or change is not StateChange.PLAYBACK:
            return
        state = from_snapshot(snapshot)
        if state is not None and state.state in _DONE_STATES:
            if (
                state.state is AudioGraphNodeState.FINISHED
                and snapshot.get("source_token") == "left"
                and self._last_channel == "right"
            ):
                return
            self._last_channel = None
            self._cancel_release()
            detach(session.close())

    def _on_closed(self, session: PlaybackSession, reason: CloseReason) -> None:
        if session is self._session:
            self._session = None
            self._last_channel = None
            self._cancel_release()

    def _arm_release(self, queued: bool) -> None:
        self._cancel_release()
        delay = self._hold_s + (TONE_DURATION_MS / 1000 if queued else 0)
        self._release_task = asyncio.get_running_loop().create_task(
            self._release_after(delay)
        )

    async def _release_after(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._release_task = None
        await self._close()

    def _cancel_release(self) -> None:
        if self._release_task is not None:
            self._release_task.cancel()
            self._release_task = None
