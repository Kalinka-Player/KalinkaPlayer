"""The server side of the SDK's DirectPlayback: a plugin plays on the renderer.

Each hold drives the renderer through its own RendererPlayer, the play
queue's, so it gets the same claim, content-URL, reconnect and idle-release
handling; the arbiter decides who may claim. The plugin names its playback
with a Track, which clients are shown in place of the queue's.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import replace
from dataclasses import dataclass
from typing import Any, Callable, Optional

from kalinka_eventbus import EventBus
from kalinka_plugin_sdk.api import ReplayEvent
from kalinka_plugin_sdk.datamodel import (
    DeviceVolume,
    PlaybackControl,
    PlaybackState,
    PlayerStateEnum,
    Track,
)
from kalinka_plugin_sdk.direct_playback import (
    DirectPlaybackListener,
    HoldEnded,
    OutputCapabilitiesListener,
    OutputUnavailable,
    RevokeReason,
    TransportKind,
    TransportRequest,
)
from kalinka_plugin_sdk.ext_device_events import (
    ExtDeviceEvent,
    ExtDeviceEventType,
    ExtDeviceState,
    VolumeChangedEvent,
)
from kalinka_plugin_sdk.inputmodule import TrackSource
from kalinka_plugin_sdk.live_audio import (
    LiveAudioRef,
    LivePolicy,
    LiveSource,
    PCM_MIME_TYPE,
)

from .config_model import KalinkaConfig
from .live_audio import LiveAudioRegistry, PcmSource
from .module_timeout import PLUGIN_CALL_TIMEOUT_S
from .output_capabilities import OutputCapabilityTracker
from .output_device_router import OutputDeviceRouter
from .playback_arbiter import PlaybackArbiter
from .playback_view import to_audio_info, to_play_id, to_state_name
from .renderer_player import OutdatedStreams, RendererPlayer
from .renderer_registry import RendererRegistry, RendererUnavailable
from .renderer_sessions import (
    CloseReason,
    RendererBusy,
    SessionOpenFailed,
    SessionPool,
)
from .repackaged_sources import RepackagedSources
from .transcoded_sources import TranscodedSources
from .stream_state import (
    AudioGraphNodeState,
    StateMonitor,
    StreamState,
    StreamErrorSource,
    new_stream_id,
)

logger = logging.getLogger(__name__.split(".")[-1])

DeviceEvents = EventBus[ExtDeviceState, ExtDeviceEventType, ExtDeviceEvent]


class _ListenerBridge:
    """Calls into the plugin, in order and one at a time, each within budget.

    A slow or failing plugin costs its own deliveries, never the arbiter's
    lock or the play queue's lane.
    """

    def __init__(self, listener: DirectPlaybackListener, label: str):
        self._listener = listener
        self._label = label
        self._calls: asyncio.Queue = asyncio.Queue()
        self._task = asyncio.get_running_loop().create_task(self._deliver())

    def send(self, method: str, *args: Any) -> None:
        self._calls.put_nowait((method, args))

    def close(self) -> None:
        """Deliver what is queued, then stop."""
        self._calls.put_nowait(None)

    def cancel(self) -> None:
        """Stop now; what is queued is never delivered."""
        self._task.cancel()

    async def _deliver(self) -> None:
        while True:
            call = await self._calls.get()
            if call is None:
                return
            method, args = call
            try:
                result = getattr(self._listener, method)(*args)
                if inspect.isawaitable(result):
                    await asyncio.wait_for(result, PLUGIN_CALL_TIMEOUT_S)
            except asyncio.TimeoutError:
                logger.warning("%s: %s took too long", self._label, method)
            except Exception:
                logger.exception("%s: %s failed", self._label, method)


_PLAYING_STATES = (AudioGraphNodeState.PREPARING, AudioGraphNodeState.STREAMING)
# A source that was playing, or paused partway, when the renderer changed.
_MOVING_STATES = (*_PLAYING_STATES, AudioGraphNodeState.PAUSED)


@dataclass(frozen=True)
class _QueuedSource:
    """One successor awaiting the renderer's source-change event."""

    stream_id: int
    source: TrackSource
    track: Track


class HolderSession:
    """One plugin's hold on the output (SDK DirectPlaybackSession).

    Also the arbiter's OutputOwner for as long as the hold lasts. Once
    ended — released, revoked, or its session lost — it never claims again.
    """

    def __init__(
        self,
        plugin_id: str,
        title: str,
        listener: DirectPlaybackListener,
        *,
        seekable: bool = True,
        config: KalinkaConfig,
        registry: RendererRegistry,
        pool: SessionPool,
        arbiter: PlaybackArbiter,
        device_router: OutputDeviceRouter,
        device_events: DeviceEvents,
        live_audio: LiveAudioRegistry | None = None,
        repackaged: RepackagedSources | None = None,
        transcoded: TranscodedSources | None = None,
    ):
        self._plugin_id = plugin_id
        self._repackaged = repackaged
        self._transcoded = transcoded
        self._control = PlaybackControl.exclusive(plugin_id, title, seekable=seekable)
        self._arbiter = arbiter
        self._router = device_router
        self._device_events = device_events
        self._config = config
        self._registry = registry
        self._pool = pool
        self._live_audio = live_audio
        self._live_source: PcmSource | None = None
        self._live_policy = LivePolicy()
        self._live_paused = False
        self._live_target: str | None = None
        self._live_unwatch: Callable[[], None] | None = None
        self._live_task: asyncio.Task | None = None
        self._bridge = _ListenerBridge(listener, plugin_id)
        self._monitor = StateMonitor()
        self._player = self._new_player()
        # Held while the player is swapped for another renderer's, and while
        # the hold's teardown stops it, so neither sees half the other.
        self._swap = asyncio.Lock()
        self._track: Optional[Track] = None
        self._source: Optional[TrackSource] = None
        # Added to the renderer's position: the source's own offset, or what show() set.
        self._timeline_offset_ms = 0
        self._queued: Optional[_QueuedSource] = None
        self._stream_id: Optional[int] = None
        self._state = PlaybackState(
            state=PlayerStateEnum.STOPPED, timestamp_ns=time.monotonic_ns()
        )
        self._reached: Optional[StreamState] = None
        self._ended = False
        self._teardown: Optional[asyncio.Future] = None
        self._consumer = asyncio.get_running_loop().create_task(self._consume())
        self._volume_watch = asyncio.get_running_loop().create_task(self._watch_volume())

    # ------------------------------------------------------------------
    # DirectPlaybackSession

    @property
    def active(self) -> bool:
        return not self._ended

    @property
    def renderer_id(self) -> Optional[str]:
        return self._player.renderer_id

    @property
    def state(self) -> PlaybackState:
        return self._state

    async def open(self, renderer_id: str) -> None:
        """Claim the renderer now, so a failure reaches the plugin's acquire."""
        await self._player.open(renderer_id, announce=True)

    async def play(
        self, source: TrackSource, track: Track, *, start_offset_ms: int = 0
    ) -> None:
        self._require_active()
        if isinstance(source.source, LiveAudioRef):
            raise ValueError("Use play_live() for a logical live source")
        if source.sequential and start_offset_ms:
            raise ValueError("a sequential source starts at its first byte")
        self._forget_live()
        self._clear_next()
        self._timeline_offset_ms = source.timeline_offset_ms
        self._start(source, track, start_offset_ms)

    async def play_live(
        self, source: LiveSource, track: Track, *, policy: LivePolicy = LivePolicy()
    ) -> None:
        self._require_active()
        if self._live_audio is None:
            raise OutputUnavailable("Live audio is unavailable on this server")
        capture = self._live_audio.resolve(source.reference, self._plugin_id)
        if capture is not source:
            raise ValueError("live source was not created by this server")
        async with self._swap:
            self._require_active()
            self._player.require_live_output(self.renderer_id)
            self._forget_live()
            self._live_source, self._live_policy = capture, policy
            self._player.retain_live_input(True)
            self._live_target = self.renderer_id
            self._track = track
            self._live_unwatch = capture.watch(self._schedule_live_refresh)
            self._timeline_offset_ms = 0
            self._reached = None
            self._start_live()

    def _start_live(self) -> None:
        capture = self._live_source
        if capture is None or capture.closed or self._live_paused or self._ended:
            return
        if self._stream_id is not None and self._reached is not None:
            self._timeline_offset_ms += self._reached.position_at(time.monotonic_ns())
        self._clear_next()
        self._player.clear_all()
        self._stream_id = None
        self._start(
            TrackSource(
                source=capture.reference,
                format=PCM_MIME_TYPE,
                audio_codec="pcm",
                sequential=True,
                live_policy=self._live_policy,
            ),
            self._track,
            0,
        )

    def _schedule_live_refresh(self, delay: float = 0) -> None:
        if self._ended or self._live_source is None:
            return
        if self._live_task is None or self._live_task.done():
            self._live_task = asyncio.create_task(self._refresh_live(delay))

    async def _refresh_live(self, delay: float) -> None:
        await asyncio.sleep(delay)
        while not self._ended and self._live_source is not None:
            async with self._swap:
                if self._live_source is None or self._ended:
                    return
                if self._live_source.closed:
                    await self.stop()
                    return
                if self._live_paused:
                    return
                try:
                    record = self._registry.get(self._live_target)
                    if record is None or not record.playable:
                        raise RendererUnavailable("Waiting for the selected output")
                    if self._player.renderer_id is None:
                        await self._player.open(self._live_target)
                    # Capture can close during the handshake. Its notification
                    # is coalesced into this refresh, so check again after open.
                    if self._live_source is None or self._ended:
                        return
                    if self._live_source.closed:
                        await self.stop()
                        # The new session has no old stream to remove, so no
                        # renderer stop event will arrive to arm idle release.
                        self._player.decline_resume()
                        return
                    self._player.require_live_output(self.renderer_id)
                    self._start_live()
                    return
                except (
                    RendererUnavailable,
                    RendererBusy,
                    SessionOpenFailed,
                    OutputUnavailable,
                    asyncio.TimeoutError,
                ) as error:
                    logger.debug(
                        "%s live output unavailable: %s", self._plugin_id, error
                    )
            await asyncio.sleep(1)

    def _forget_live(self) -> None:
        self._player.retain_live_input(False)
        if self._live_unwatch is not None:
            self._live_unwatch()
            self._live_unwatch = None
        task, self._live_task = self._live_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        self._live_source = None
        self._live_paused = False
        self._live_target = None

    async def show(self, track: Track, position_ms: int) -> None:
        self._require_active()
        if self._source is None or self._reached is None:
            raise ValueError("nothing plays to show a track for")
        if not self._source.sequential:
            raise ValueError("only a sequential source moves on by itself")
        self._track = track
        self._timeline_offset_ms = position_ms - self._reached.position_at(
            time.monotonic_ns()
        )
        self._publish(self._reached)

    async def set_next(
        self, source: Optional[TrackSource], track: Optional[Track] = None
    ) -> None:
        self._require_active()
        if source is not None:
            if track is None:
                raise ValueError("a queued source needs track metadata")
            if source.sequential:
                raise ValueError("a sequential source cannot be queued ahead")
            if self._source is None:
                raise ValueError("play a source before setting its successor")
        self._clear_next()
        if source is not None:
            stream_id = new_stream_id()
            self._queued = _QueuedSource(stream_id, source, track)
            self._player.append(stream_id, source, 0)

    def _clear_next(self) -> None:
        queued, self._queued = self._queued, None
        if queued is not None:
            self._player.remove(queued.stream_id)

    async def pause(self) -> None:
        self._require_active()
        if self._live_source is not None:
            if self._reached is not None:
                self._timeline_offset_ms += self._reached.position_at(
                    time.monotonic_ns()
                )
            self._live_paused = True
            self._player.clear_all()
            self._stream_id = None
            self._publish(
                StreamState(
                    state=AudioGraphNodeState.PAUSED, timestamp=time.monotonic_ns()
                )
            )
            return
        self._player.pause()

    async def resume(self) -> None:
        self._require_active()
        if self._live_source is not None:
            self._live_paused = False
            self._schedule_live_refresh()
            return
        self._player.resume()

    async def stop(self) -> None:
        self._require_active()
        self._forget_live()
        self._clear_next()
        stream_id, self._stream_id = self._stream_id, None
        self._source = None
        self._timeline_offset_ms = 0
        if stream_id is not None:
            self._player.remove(stream_id)
        self._publish(
            StreamState(
                state=AudioGraphNodeState.STOPPED,
                timestamp=time.monotonic_ns(),
            )
        )

    async def seek(self, position_ms: int) -> None:
        self._require_active()
        if self._source is not None and self._source.sequential:
            raise ValueError("a sequential source cannot seek; play a new one")
        self._player.seek(position_ms)

    async def set_volume(self, percent: int) -> None:
        self._require_active()
        device = self._router.current()
        if device is None:
            raise OutputUnavailable("nothing controls this renderer's volume")
        # A device counts in its own steps, up to its own maximum.
        full = (await device.get_volume()).max_volume or 100
        await device.set_volume(round(percent * full / 100))

    async def get_volume(self) -> Optional[DeviceVolume]:
        device = self._router.current()
        return await device.get_volume() if device is not None else None

    async def release(self) -> None:
        if await self._end(None):
            await self._arbiter.release(self)

    # ------------------------------------------------------------------
    # OutputOwner

    @property
    def control(self) -> PlaybackControl:
        return self._control

    async def preempt(self, reason: RevokeReason) -> None:
        await self._end(reason)

    def snapshot(self) -> Optional[PlaybackState]:
        return self._state

    def handle_command(self, request: TransportRequest) -> bool:
        if self._ended:
            return False
        if request.kind is TransportKind.SEEK and not self._control.seekable:
            return True
        self._bridge.send("on_command", request)
        return True

    async def move_to(self, renderer_id: str, commit: Callable[[], None]) -> None:
        """Carry on on another renderer, from where playback has reached.

        The stream is the one already playing, at the same address; the
        target is claimed before the current renderer is given up. A paused
        track stays paused.
        """
        if (
            self._live_source is None
            and self._source is not None
            and self._source.sequential
            and renderer_id != self.renderer_id
        ):
            await self._on_session_lost(CloseReason.RENDERER_LOST)
            commit()
            return
        async with self._swap:
            old = self._player
            if (
                self._ended
                or old.renderer_id == renderer_id
                or (old.renderer_id is None and self._live_source is None)
            ):
                commit()
                return
            player = self._new_player()
            try:
                if self._live_source is not None:
                    player.require_live_output(renderer_id)
                    player.retain_live_input(True)
                await player.open(renderer_id, announce=False)
            except HoldEnded:
                await player.shutdown()
                commit()
                return
            except BaseException:
                await player.shutdown()
                raise
            commit()
            reached = old.get_state()
            queued, self._queued = self._queued, None
            self._player = player
            # Not release(): its STOPPED would reach clients and the plugin
            # as the playback ending, when it is only moving.
            await old.shutdown()
            await player.announce()
            if self._live_source is not None:
                self._live_target = renderer_id
                task, self._live_task = self._live_task, None
                if task is not None and task is not asyncio.current_task():
                    task.cancel()
                self._start_live()
                return
            if reached.state in _MOVING_STATES and self._source is not None:
                self._start(
                    self._source,
                    self._track,
                    reached.position_at(time.monotonic_ns()),
                )
                if queued is not None:
                    await self.set_next(queued.source, queued.track)
                if reached.state is AudioGraphNodeState.PAUSED:
                    self._player.pause()
                logger.info("%s moved to renderer %s", self._plugin_id, renderer_id)
                return
        await self._on_session_lost(None)

    # ------------------------------------------------------------------

    def _new_player(self) -> RendererPlayer:
        player = RendererPlayer(
            self._config,
            self._registry,
            self._pool,
            self._monitor,
            before_claim=self._before_claim,
            live_audio=self._live_audio,
            repackaged=self._repackaged,
            transcoded=self._transcoded,
        )
        player.on_interrupted(self._replay)
        player.on_outdated(self._send_anew)
        player.on_session_lost(self._on_session_lost)
        return player

    def _start(self, source: TrackSource, track: Optional[Track], offset_ms: int) -> None:
        stream_id = new_stream_id()
        previous = self._stream_id
        self._stream_id, self._source, self._track = stream_id, source, track
        # The queue's replace: the new stream queues behind the old, whose
        # removal hands over to it.
        self._player.append(stream_id, source, offset_ms)
        if previous is not None:
            self._player.remove(previous)
        self._publish(
            StreamState(
                state=AudioGraphNodeState.PREPARING,
                position=offset_ms,
                timestamp=time.monotonic_ns(),
            )
        )

    async def _before_claim(self, _renderer_id: str) -> None:
        if self._ended:
            raise HoldEnded("the hold on the output has ended")
        await self._arbiter.acquire(self)

    async def _replay(self, position_ms: int) -> None:
        """The renderer can play again after cutting the track short, having
        come back or applied a setting: the same stream from where it was.

        A sequential stream cannot be opened again, so only the plugin can
        make a new one. On the session it was cut short on, the plugin is
        shown the stop and the hold stays for it; a session that ended takes
        the hold with it."""
        if self._ended or self._source is None or self._track is None:
            return
        if self._live_source is not None:
            self._schedule_live_refresh(0.25)
            return
        if self._source.sequential:
            if not self._player.decline_resume():
                await self._on_session_lost(CloseReason.RENDERER_LOST)
            return
        queued = self._queued
        await self.play(self._source, self._track, start_offset_ms=position_ms)
        if queued is not None:
            await self.set_next(queued.source, queued.track)

    async def _send_anew(self, outdated: OutdatedStreams) -> None:
        """The conversion settings changed for these."""
        if self._ended:
            return
        if outdated.playing is not None:
            self._follow_to(outdated.playing)
            if outdated.playing == self._stream_id:
                await self._replay(outdated.position_ms)
            return
        queued = self._queued
        if queued is not None and queued.stream_id in outdated.queued:
            await self.set_next(queued.source, queued.track)

    async def _on_session_lost(self, reason: Optional[CloseReason]) -> None:
        if (
            self._live_source is not None
            and not self._live_source.closed
            and reason
            in (
                CloseReason.RENDERER_LOST,
                CloseReason.RENDERER_RESTARTED,
                CloseReason.RENDERER_SHUTDOWN,
            )
        ):
            self._schedule_live_refresh(1)
            return
        cause = RevokeReason.IDLE if reason is None else RevokeReason.OUTPUT_LOST
        if await self._end(cause):
            await self._arbiter.release(self)

    async def _end(self, reason: Optional[RevokeReason]) -> bool:
        """End the hold once; False when it had already ended."""
        if self._ended:
            if self._teardown is not None:
                await asyncio.shield(self._teardown)
            return False
        self._ended = True
        self._forget_live()
        self._queued = None
        self._volume_watch.cancel()
        self._teardown = asyncio.ensure_future(self._stop_player())
        await asyncio.shield(self._teardown)
        if reason is not None:
            logger.info("%s lost the output (%s)", self._plugin_id, reason.value)
            self._bridge.send("on_revoked", reason)
        self._bridge.close()
        return True

    async def _stop_player(self) -> None:
        async with self._swap:
            await self._player.release()
            await self._player.shutdown()
        self._monitor.stop()

    def _follow_to(self, stream_id: Optional[int]) -> None:
        """Take up the queued source if that is what plays now."""
        queued = self._queued
        if queued is None or stream_id != queued.stream_id:
            return
        previous = self._stream_id
        self._stream_id = queued.stream_id
        self._source, self._track = queued.source, queued.track
        self._timeline_offset_ms = queued.source.timeline_offset_ms
        self._queued = None
        if previous is not None:
            self._player.remove(previous)
        self._bridge.send("on_next_started", queued.track)

    async def _consume(self) -> None:
        async for state in self._monitor:
            if self._ended:
                continue
            if self._live_source is not None and self._live_paused:
                continue  # Queue-clear acknowledgements must not erase PAUSED.
            if self._stream_id in state.dropped:
                self._clear_next()
            self._follow_to(state.stream_id)
            if state.stream_id is not None and state.stream_id != self._stream_id:
                continue
            if state.state is AudioGraphNodeState.SOURCE_CHANGED:
                continue
            if (
                state.state is AudioGraphNodeState.ERROR
                and self._live_source is not None
                and not self._live_source.closed
                and state.error is not None
                and state.error.source is StreamErrorSource.HTTP_STREAM
            ):
                self._schedule_live_refresh(0.5)
                # Recoverable transport lag is buffering, not a fatal input
                # error: plugins must keep receiving rather than pause phones.
                self._publish(
                    replace(state, state=AudioGraphNodeState.PREPARING, error=None)
                )
                continue
            if state.state is AudioGraphNodeState.FINISHED:
                if self._live_source is not None and not self._live_source.closed:
                    self._schedule_live_refresh(0.1)
                    continue
                if self._source is None:
                    continue
                if self._queued is not None:
                    continue
                self._reached = None
                # The plugin decides whether to play, stop, or release.
                self._bridge.send("on_finished")
                continue
            self._publish(state)

    async def _watch_volume(self) -> None:
        """Tell the plugin the output's volume: now, and at every change.

        The bus carries only the device in charge of the active renderer's
        volume, which is the one the hold plays through.
        """
        async with self._device_events.stream([ExtDeviceEventType.VolumeChanged]) as events:
            async for event in events:
                if isinstance(event, ReplayEvent):
                    self._bridge.send("on_volume", event.state.volume)
                elif isinstance(event, VolumeChangedEvent):
                    self._bridge.send("on_volume", event.volume)

    def _publish(self, state: StreamState) -> None:
        # Timestamped control points let plugins advance their own clocks,
        # just like the play queue. Quiet playback needs no renderer polling.
        self._reached = state
        media = self._player.stream_image(self._stream_id) or self._source
        self._state = PlaybackState(
            state=to_state_name(state.state),
            current_track=self._track,
            index=None,
            position=state.position_at(time.monotonic_ns()) + self._timeline_offset_ms,
            message=state.error.message if state.error else None,
            audio_info=to_audio_info(state.stream_info),
            mime_type=media.format if media else None,
            audio_codec=media.audio_codec if media else None,
            transcoded=self._player.transcoded_format(self._stream_id),
            stream_url=self._player.stream_uri(self._stream_id),
            play_id=to_play_id(state.state, self._stream_id),
            timestamp_ns=time.monotonic_ns(),
        )
        self._arbiter.report(self, self._state)
        self._bridge.send("on_state", self._state)

    def _require_active(self) -> None:
        if self._ended:
            raise HoldEnded("the hold on the output has ended")


class DirectPlaybackService:
    """SDK DirectPlayback for one plugin; the server binds its plugin id."""

    def __init__(
        self,
        plugin_id: str,
        *,
        config: KalinkaConfig,
        registry: RendererRegistry,
        capabilities: OutputCapabilityTracker,
        pool: SessionPool,
        arbiter: PlaybackArbiter,
        device_router: Callable[[], Optional[OutputDeviceRouter]],
        device_events: DeviceEvents,
        live_audio: LiveAudioRegistry | None = None,
        repackaged: RepackagedSources | None = None,
        transcoded: TranscodedSources | None = None,
    ):
        self._plugin_id = plugin_id
        self._live_audio = live_audio
        self._repackaged = repackaged
        self._transcoded = transcoded
        self._config = config
        self._registry = registry
        self._capabilities = capabilities
        self._pool = pool
        self._arbiter = arbiter
        self._device_router = device_router
        self._device_events = device_events
        self._session: Optional[HolderSession] = None

    async def acquire(
        self, title: str, listener: DirectPlaybackListener, *, seekable: bool = True
    ) -> HolderSession:
        if self._session is not None:
            await self._session.release()
            self._session = None
        router = self._device_router()
        if router is None or self._registry.active_id() is None:
            raise OutputUnavailable("no renderer is connected")
        session = HolderSession(
            self._plugin_id,
            title,
            listener,
            seekable=seekable,
            config=self._config,
            registry=self._registry,
            pool=self._pool,
            arbiter=self._arbiter,
            device_router=router,
            device_events=self._device_events,
            live_audio=self._live_audio,
            repackaged=self._repackaged,
            transcoded=self._transcoded,
        )
        await self._arbiter.acquire(session)
        # Resolved after the queue let go: its claim no longer pins the choice.
        renderer_id = self._registry.active_id()
        try:
            if renderer_id is None:
                raise RendererUnavailable("no renderer is connected")
            await session.open(renderer_id)
        except (
            HoldEnded,
            RendererUnavailable,
            RendererBusy,
            SessionOpenFailed,
            asyncio.TimeoutError,
        ) as exc:
            await session.release()
            raise OutputUnavailable(str(exc) or "the renderer did not answer") from None
        self._session = session
        logger.info("%s took renderer %s", self._plugin_id, renderer_id)
        return session

    def watch_output_capabilities(
        self, listener: OutputCapabilitiesListener
    ) -> Callable[[], None]:
        bridge = _ListenerBridge(listener, self._plugin_id)
        stop_watching = self._capabilities.watch(
            lambda capabilities: bridge.send("on_output_capabilities", capabilities)
        )

        def stop() -> None:
            stop_watching()
            bridge.cancel()

        return stop
