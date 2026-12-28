"""What the library's background work needs to know of playback."""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

from kalinka_plugin_sdk.api import ReplayEvent
from kalinka_plugin_sdk.datamodel import PlaybackState, PlayerStateEnum
from kalinka_plugin_sdk.events import PlaybackStateChangedEvent, PlayQueueEventType

from .scan_control import SharedFlag

logger = logging.getLogger(__name__.split(".")[-1])

#: How long nothing has to play before music counts as stopped, so that a
#: pause or a change of album does not set off work the next track would stop.
QUIET_S = 300.0


async def follow_playback(
    listener, on_state: Callable[[PlaybackState], Awaitable[None]]
) -> None:
    """Hand ``on_state`` every playback state in order, the current one first.

    Runs until cancelled. A subscription that fails is made again, and starts
    from the state playback is in by then.

    @param listener The plugin context's play queue event listener.
    """
    while True:
        try:
            async with listener.stream([PlayQueueEventType.PlaybackStateChanged]) as stream:
                async for event in stream:
                    if isinstance(event, PlaybackStateChangedEvent):
                        await on_state(event.state)
                    elif isinstance(event, ReplayEvent):
                        await on_state(event.state.playback_state)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Following playback failed: %s", e, exc_info=True)
            await asyncio.sleep(1)


class PlaybackMarker:
    """
    @brief Keeps a flag other processes read set while music plays, and until
    nothing has played for a while.
    """

    def __init__(self, playing: SharedFlag, quiet_s: float = QUIET_S):
        self._playing = playing
        self._quiet_s = quiet_s
        self._clearing: Optional[asyncio.TimerHandle] = None

    async def run(self, listener) -> None:
        """Follow playback until cancelled."""
        try:
            await follow_playback(listener, self._mark)
        finally:
            self._keep()

    async def _mark(self, state: PlaybackState) -> None:
        if state.state in (PlayerStateEnum.PLAYING, PlayerStateEnum.BUFFERING):
            self._keep()
            self._playing.set()
        elif self._clearing is None:
            self._clearing = asyncio.get_running_loop().call_later(
                self._quiet_s, self._playing.clear
            )

    def _keep(self) -> None:
        if self._clearing is not None:
            self._clearing.cancel()
            self._clearing = None
