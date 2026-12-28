"""Following playback: the library's background work is told whether music plays."""

import asyncio
import contextlib

import pytest

from kalinka_plugin_sdk.api import ReplayEvent
from kalinka_plugin_sdk.datamodel import PlaybackMode, PlaybackState, PlayerStateEnum
from kalinka_plugin_sdk.events import PlaybackStateChangedEvent, PlayQueueState

from kalinka_plugin_localfiles import playback
from kalinka_plugin_localfiles.playback import PlaybackMarker, follow_playback
from kalinka_plugin_localfiles.scan_control import SharedFlag

QUIET_S = 0.05


class _Listener:
    """A play queue bus: a replay of ``current`` first, then what is emitted."""

    def __init__(self, current=PlayerStateEnum.STOPPED):
        self.current = current
        self.events = asyncio.Queue()
        self.subscriptions = 0

    @contextlib.asynccontextmanager
    async def stream(self, event_types):
        self.subscriptions += 1
        yield self._events()

    async def _events(self):
        state = PlayQueueState(
            playback_state=PlaybackState(state=self.current),
            track_list=[],
            playback_mode=PlaybackMode(
                shuffle=False, repeat_single=False, repeat_all=False
            ),
        )
        yield ReplayEvent[PlayQueueState](
            state_type="PlayQueueState", state=state, server_time_ns=0, seq=0
        )
        while True:
            event = await self.events.get()
            if isinstance(event, Exception):
                raise event
            yield event

    async def emit(self, state):
        self.current = state
        self.events.put_nowait(PlaybackStateChangedEvent(state=PlaybackState(state=state)))
        await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def _marked(listener, quiet_s=QUIET_S):
    playing = SharedFlag()
    task = asyncio.create_task(PlaybackMarker(playing, quiet_s).run(listener))
    await asyncio.sleep(0.01)
    try:
        yield playing
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [PlayerStateEnum.PLAYING, PlayerStateEnum.BUFFERING])
async def test_music_that_plays_or_is_about_to_counts(state):
    async with _marked(listener := _Listener()) as playing:
        assert not playing.is_set()
        await listener.emit(state)
        assert playing.is_set()


@pytest.mark.asyncio
async def test_what_already_played_counts():
    async with _marked(_Listener(PlayerStateEnum.PLAYING)) as playing:
        assert playing.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", [PlayerStateEnum.PAUSED, PlayerStateEnum.STOPPED, PlayerStateEnum.ERROR]
)
async def test_it_has_stopped_once_it_was_quiet_for_a_while(state):
    async with _marked(listener := _Listener(PlayerStateEnum.PLAYING)) as playing:
        await listener.emit(state)
        assert playing.is_set()
        await asyncio.sleep(2 * QUIET_S)
        assert not playing.is_set()


@pytest.mark.asyncio
async def test_a_short_pause_is_not_quiet():
    async with _marked(listener := _Listener(PlayerStateEnum.PLAYING)) as playing:
        await listener.emit(PlayerStateEnum.PAUSED)
        await listener.emit(PlayerStateEnum.PLAYING)
        await asyncio.sleep(2 * QUIET_S)
        assert playing.is_set()


@pytest.mark.asyncio
async def test_a_later_word_that_nothing_plays_does_not_start_the_wait_again():
    async with _marked(listener := _Listener(PlayerStateEnum.PLAYING), 0.1) as playing:
        for _ in range(12):
            await listener.emit(PlayerStateEnum.STOPPED)
        assert not playing.is_set()


@pytest.mark.asyncio
async def test_a_failed_subscription_is_made_again_from_the_current_state(monkeypatch):
    listener = _Listener()
    seen = []

    async def note(state):
        seen.append(state.state)

    sleep = asyncio.sleep
    monkeypatch.setattr(playback.asyncio, "sleep", lambda _: sleep(0))
    task = asyncio.create_task(follow_playback(listener, note))
    listener.events.put_nowait(RuntimeError("the bus went away"))
    listener.current = PlayerStateEnum.PLAYING
    async with asyncio.timeout(5):
        while listener.subscriptions < 2 or len(seen) < 2:
            await sleep(0.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert seen[-1] is PlayerStateEnum.PLAYING
