"""The play queue's player, backed by a session on the active renderer.

Presents the surface the embedded AudioPlayer had — append / remove /
clear_all / pause / resume / stop / seek / get_state, plus monitor() — so the
play queue does not know playback moved out of process. Commands stay
fire-and-forget: they return at once and their effect comes back as state,
delivered through the monitor in the same StreamState shape the native player
produced.

A renderer can also go away mid-track and come back able to play, or stop the
track to apply one of its settings, which no in-process player did: that
arrives as on_interrupted() rather than a stop, because only the queue can
resolve the track again.

The session is opened on demand: the first append() claims the registry's
active renderer (the client-selected one when connected, otherwise the first
connected). It is released when playback stops — stop() closes it
immediately, a finished or errored queue releases it after a short grace, and a
paused one after a longer timeout. A session the renderer side ends
(restart, another Core, renderer lost) surfaces as a STOPPED state with a
message; the next play opens a fresh one.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Optional

from kalinka_plugin_sdk.direct_playback import OutputUnavailable
from kalinka_plugin_sdk.datamodel import TranscodedFormat
from kalinka_plugin_sdk.inputmodule import DiscImage, TrackSource
from kalinka_plugin_sdk.live_audio import LiveAudioRef

from .config_model import KalinkaConfig
from .music_run import MusicRun
from .live_audio import LiveAudioRegistry
from .renderer_registry import RendererRegistry, RendererUnavailable
from .renderer_sessions import (
    CloseReason,
    PlaybackSession,
    RendererBusy,
    SessionNotActive,
    SessionOpenFailed,
    SessionPool,
    SessionState,
)
from .renderer_state import StateChange
from .repackaged_sources import RepackagedSources
from .source_routes import Delivery, SourceRoutes
from .stream_state import (
    AudioGraphNodeState,
    StateMonitor,
    StreamError,
    StreamErrorSource,
    StreamState,
    from_snapshot,
    to_error,
    to_source_token,
    to_stream_id,
)
from .tasks import detach
from .transcoded_sources import TranscodedRoute, TranscodedSources

logger = logging.getLogger(__name__.split(".")[-1])

# How long a finished / stopped / errored session is held before release, so an
# auto-advance that is still resolving the next URL does not reopen every time.
IDLE_RELEASE_TIMEOUT_S = 15.0
_SWITCH_DRIFT_MS = 250
_MAX_SWITCH_LEAD_MS = 1000

# How long a paused session is held before release; a config setting later.
PAUSE_RELEASE_TIMEOUT_S = 600.0


# Reasons the play queue need not hear about: the first is our own close, the
# second is the whole server going down.
_QUIET_CLOSE_REASONS = {CloseReason.CLOSED_BY_SERVER, CloseReason.SHUTDOWN}

# The renderer is there to play again as soon as it is asked.
_RESUMABLE_CLOSE_REASONS = {CloseReason.RENDERER_RESTARTED}

# Playing as a listener would have it, a stall and a gapless switch included.
PLAYING_STATES = (
    AudioGraphNodeState.PREPARING,
    AudioGraphNodeState.STREAMING,
    AudioGraphNodeState.SOURCE_CHANGED,
)


@dataclass(frozen=True)
class OutdatedStreams:
    """What is no longer sent as the conversion settings ask."""

    #: The playing stream, and where to play it again from; None when it is up
    #: to date, or cannot start there.
    playing: Optional[int]
    position_ms: int
    #: Those behind it.
    queued: frozenset[int]


@dataclass
class _Opening:
    """A queued source can change position or format until its first send."""

    position_ms: int
    task: Optional[asyncio.Task[Delivery]] = None

    def cancel(self) -> None:
        if self.task is not None:
            self.task.cancel()
            self.task = None


class RendererPlayer:

    def __init__(
        self,
        config: KalinkaConfig,
        registry: RendererRegistry,
        sessions: SessionPool,
        monitor: StateMonitor,
        *,
        before_claim: Optional[Callable[[str], Awaitable[None]]] = None,
        live_audio: Optional[LiveAudioRegistry] = None,
        repackaged: Optional[RepackagedSources] = None,
        transcoded: Optional[TranscodedSources] = None,
    ):
        self._config = config
        self._routes = SourceRoutes(registry, live_audio, repackaged, transcoded)
        self._routes.changed = self._timeline_changed
        self._handoff = None
        self._seek_revision = 0
        self._pending_music: Optional[MusicRun] = None
        self._rejoining: Optional[MusicRun] = None
        self._preparing_music: Optional[asyncio.Task[Delivery]] = None
        # Where a paused transcoded track was sought to: it cannot be sought,
        # only converted anew from there, which waits for the resume.
        self._resume_at: Optional[int] = None
        # The last stream the renderer spoke of, and a seek in the transcoded
        # one after it, which waits until the renderer has come to that.
        self._announced: Optional[int] = None
        # Sent before the renderer stopped, which may report on it until the next.
        self._taken_back: frozenset[int] = frozenset()
        self._seek_once_announced: Optional[int] = None
        # Likewise for conversion settings that changed before it was.
        self._reconvert_once_announced = False
        self._pause_requested = False
        self._outdated: Optional[Callable[[OutdatedStreams], Any]] = None
        # The last stream that was reported to play or to be paused.
        self._heard: Optional[int] = None
        self._unfollow = (
            transcoded.on_settings_changed(self._follow_conversion_settings)
            if transcoded is not None
            else lambda: None
        )
        self._live_input = False
        self._opening: dict[int, _Opening] = {}
        self._refused: Optional[Callable[[int, str], Awaitable[None]]] = None
        self._switches: dict[int, Delivery] = {}
        # Awaited with the renderer id before every claim, so whoever owns
        # the output can hand it over first.
        self._before_claim = before_claim
        self._registry = registry
        self._pool = sessions
        # Passed in, not owned: the queue listens to one monitor for its whole
        # life, while a player lasts only as long as the renderer it drives.
        self._monitor = monitor
        self._last_state = StreamState(
            state=AudioGraphNodeState.STOPPED, timestamp=time.monotonic_ns()
        )
        self._session: Optional[PlaybackSession] = None
        self._interrupted: Optional[Callable[[int], Any]] = None
        self._session_lost: Optional[Callable[[Optional[CloseReason]], Any]] = None
        # How each stream the renderer holds reaches it, in playing order.
        self._streams: dict[int, Delivery] = {}
        # Commands are applied strictly in call order by one sender task.
        self._ops: asyncio.Queue = asyncio.Queue()
        self._sender_task: Optional[asyncio.Task] = None
        self._release_task: Optional[asyncio.Task] = None
        # Bumped on every published state; an armed release fires only if the
        # player is still in the state that armed it.
        self._epoch = 0

    # ------------------------------------------------------------------
    # The AudioPlayer surface

    def get_state(self) -> StreamState:
        return self._last_state

    def stream_uri(self, stream_id: Optional[int]) -> Optional[str]:
        """Where the renderer is fetching this stream from, while it holds it."""
        if stream_id is None:
            return None
        stream = self._streams.get(stream_id)
        return stream.uri if stream and not (stream.transcoded or stream.passthrough) else None

    def stream_image(self, stream_id: Optional[int]) -> Optional[DiscImage]:
        """The disc fetched for this stream, when the renderer took that option."""
        stream = self._streams.get(stream_id) if stream_id is not None else None
        return stream.image if stream else None

    def unplayable_reason(self, source: TrackSource) -> Optional[str]:
        """Why the renderer an append would go to cannot play ``source``, fit
        for the user; None when it can, or when none is there to ask."""
        renderer_id = self._held_renderer_id() or self._registry.active_id()
        return self._routes.unplayable_reason(source, renderer_id)

    def on_interrupted(self, callback: Callable[[int], Any]) -> None:
        """Called with the position when playback was cut short but the
        renderer can play again. An async callback runs on its own; an owner
        that cannot play the track again says so with decline_resume()."""
        self._interrupted = callback

    def on_refused(self, callback: Callable[[int, str], Awaitable[None]]) -> None:
        """Notify the queue when a pending source can no longer play."""
        self._refused = callback

    def on_outdated(self, callback: Callable[[OutdatedStreams], Any]) -> None:
        """Called when the conversion settings ask for streams to be sent anew.
        An async callback runs on its own."""
        self._outdated = callback

    def decline_resume(self) -> bool:
        """The owner cannot play again what was cut short. While the session
        it was cut short on is still held, report the stop it was spared, and
        the idle release follows as after any stop; False once that session
        has ended."""
        if self._session is None:
            return False
        self._publish(
            StreamState(
                state=AudioGraphNodeState.STOPPED, timestamp=time.monotonic_ns()
            )
        )
        return True

    def on_session_lost(
        self, callback: Callable[[Optional[CloseReason]], Any]
    ) -> None:
        """Called when the session goes without this player's owner asking:
        with the renderer's close reason, or None after the idle timeout. Not
        called for a close resumed through on_interrupted()."""
        self._session_lost = callback

    def transcoded_format(
        self, stream_id: Optional[int]
    ) -> Optional[TranscodedFormat]:
        """What the renderer is sent of a transcoded stream; None for others."""
        route = self._transcoded_route(stream_id)
        return route.sent_format() if route is not None else None

    def on_successor(self, callback, handoff) -> None:
        self._routes.successor = callback
        self._handoff = handoff

    def _music(self, stream_id: Optional[int]) -> Optional[MusicRun]:
        route = self._transcoded_route(stream_id)
        return route.music if route else None

    def continuous(self, stream_id: Optional[int]) -> bool:
        return self._music(stream_id) is not None

    def needs_fresh_reader(self, stream_id: int) -> bool:
        """A pending delivery can still resolve to a single-use reader."""
        return stream_id not in self._streams or self.continuous(stream_id)

    def joining(self, stream_id: Optional[int]) -> bool:
        run = self._music(stream_id)
        return run is not None and run.joining

    def revalidate_music(self) -> list[int]:
        """Return queued generations whose committed successor cannot be changed."""
        replace_queued = []
        for stream_id in self._streams:
            run = self._music(stream_id)
            if run is None or run.revise():
                continue
            if stream_id != self._last_state.stream_id:
                replace_queued.append(stream_id)
            elif self._last_state.state in PLAYING_STATES:
                self.seek(self._last_state.position_at(time.monotonic_ns()))
            elif self._last_state.state is AudioGraphNodeState.PAUSED:
                self._hold_at(self._last_state.position)
        return replace_queued

    def append(
        self, stream_id: int, source: TrackSource, start_offset_ms: int = 0
    ) -> None:
        """start_offset_ms starts the source partway in, without a seek."""
        self._opening[stream_id] = _Opening(start_offset_ms)
        self._submit("append", stream_id, source)

    def opening(self, stream_id: int) -> bool:
        """Whether the source is still being prepared for its first send."""
        return stream_id in self._opening

    def seek_start(self, stream_id: int, position_ms: int) -> None:
        """Seek the selection even while the renderer still reports its predecessor."""
        opening = self._opening.get(stream_id)
        if opening is not None:
            opening.position_ms = position_ms
            opening.cancel()
        else:
            self._cancel_seek()
            self._submit("seek", position_ms, self._seek_revision, stream_id)

    def _cancel_openings(self) -> None:
        for opening in self._opening.values():
            opening.cancel()
        self._opening.clear()

    async def prepare_switch(
        self, current: int, stream_id: int, source: TrackSource
    ) -> Optional[Delivery]:
        """Open a new transport while the current one plays. The caller owns the result."""
        session = self._session
        if not session or not session.connected or self._pause_requested:
            return None
        lead_ms = 0
        for _ in range(2):
            if (
                current not in self._streams or self._announced != current
                or self._last_state.state not in PLAYING_STATES
            ):
                return None
            position = self._restart_position(current, lead_ms)
            if position is None:
                return None
            started = time.monotonic_ns()
            delivery = await self._routes.deliver(
                source, session.renderer_id, position, stream_id, staged=True
            )
            try:
                if not await delivery.ready() or current not in self._streams:
                    delivery.release()
                    return None
                cursor = self._restart_position(current)
                if cursor is None:
                    delivery.release()
                    return None
                if not delivery.transcoded:
                    delivery.start_offset_ms = delivery.begun_at_ms = cursor
                    return delivery
                if lead_ms and position > cursor:
                    await asyncio.sleep(min(lead_ms, position - cursor) / 1000)
                    if current not in self._streams:
                        delivery.release()
                        return None
                    cursor = self._restart_position(current)
                    if cursor is None:
                        delivery.release()
                        return None
                if abs(cursor - position) <= _SWITCH_DRIFT_MS:
                    return delivery
                # A retry targeting the current cursor would fall behind by the same amount.
                elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
                if abs(cursor - position - elapsed_ms) <= _SWITCH_DRIFT_MS:
                    lead_ms = min(elapsed_ms, _MAX_SWITCH_LEAD_MS)
            except BaseException:
                delivery.release()
                raise
            delivery.release()
        logger.warning("Conversion opened too far behind playback, keeping the current stream")
        return None

    def switch(self, current: int, stream_id: int, delivery: Delivery) -> bool:
        """Take ownership only while the prepared route still matches playback."""
        session = self._session
        if (
            not session or not session.connected or self._pause_requested
            or current != self._announced
            or current not in self._streams or self._last_state.state not in PLAYING_STATES
            or self._routes.outdated(delivery, session.renderer_id)
        ):
            return False
        self._switches[stream_id] = delivery
        self._submit("switch", stream_id, session)
        return True

    def _cancel_seek(self) -> None:
        self._seek_revision += 1
        if self._preparing_music:
            self._preparing_music.cancel()

    def remove(self, stream_id: int) -> None:
        opening = self._opening.pop(stream_id, None)
        if opening is not None:
            opening.cancel()
            return
        if self._pending_music and self._pending_music.current.id == stream_id:
            self._cancel_seek()
            self._pending_music = None
        self._submit("remove", stream_id, self._music(stream_id))

    def clear_all(self) -> None:
        self._cancel_openings()
        self._cancel_seek()
        self._submit("clear_all")

    def pause(self) -> None:
        if self._pending_music and self._last_state.state is AudioGraphNodeState.PREPARING:
            self._cancel_seek()
            self._hold_at(self._last_state.position)
        self._submit("pause")

    def resume(self) -> None:
        self._submit("resume")

    def stop(self) -> None:
        self._cancel_openings()
        self._cancel_seek()
        self._submit("stop")

    def seek(self, position_ms: int) -> int:
        route = self._transcoded_route(self._last_state.stream_id)
        if route and route.music:
            target = route.seekable_position(position_ms)
            if target is None:
                return position_ms
            if self._last_state.state is AudioGraphNodeState.PAUSED:
                self._cancel_seek()
                self._hold_at(target)
                return position_ms
            if self._last_state.state in PLAYING_STATES:
                self._pending_music = route.music
                self._show_target(target)
        self._cancel_seek()
        self._submit("seek", position_ms, self._seek_revision, None)
        # Echo the target; the reached position comes back as state.
        return position_ms

    async def shutdown(self) -> None:
        """Drop the session and stop the sender; the monitor is the caller's."""
        self._unfollow()
        self._cancel_openings()
        for delivery in self._switches.values():
            delivery.release()
        self._switches.clear()
        self._release_streams()
        tasks = (self._release_task, self._sender_task)
        self._release_task = None
        self._sender_task = None
        for task in tasks:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        session, self._session = self._session, None
        if session is not None and session.state is not SessionState.CLOSED:
            await session.close(CloseReason.CLOSED_BY_SERVER)

    # ------------------------------------------------------------------
    # Command delivery

    def _submit(self, op: str, *args) -> None:
        if self._sender_task is None or self._sender_task.done():
            self._sender_task = asyncio.get_running_loop().create_task(self._run())
        self._ops.put_nowait((op, args))

    async def _run(self) -> None:
        # Not `while True`: Python 3.11's wait_for can swallow the cancellation
        # when the command it guards has just finished.
        while self._sender_task is asyncio.current_task():
            op, args = await self._ops.get()
            try:
                await self._dispatch(op, *args)
            except (
                OutputUnavailable,
                RendererUnavailable,
                RendererBusy,
                SessionOpenFailed,
                SessionNotActive,
                asyncio.TimeoutError,
            ) as exc:
                logger.warning("Renderer command %s failed: %s", op, exc)
                if self._live_input and self._interrupted is not None:
                    self._publish(
                        replace(
                            self._last_state,
                            state=AudioGraphNodeState.PREPARING,
                            position=self._last_state.position_at(time.monotonic_ns()),
                            timestamp=time.monotonic_ns(),
                            error=None,
                        )
                    )
                    self._resume(0)
                    continue
                self._publish(
                    StreamState(
                        state=AudioGraphNodeState.ERROR,
                        timestamp=time.monotonic_ns(),
                        error=StreamError(
                            source=StreamErrorSource.AUDIO_OUTPUT,
                            message=str(exc) or "renderer unavailable",
                        ),
                    )
                )
            except Exception:
                logger.exception("Renderer command %s failed", op)

    async def _prepare_append(
        self, stream_id: int, source: TrackSource
    ) -> Optional[tuple[PlaybackSession, Delivery]]:
        opening = self._opening.get(stream_id)
        if opening is None:
            return None
        try:
            if isinstance(source.source, LiveAudioRef):
                session = self._session
                if (
                    session is None
                    or session.state is not SessionState.ACTIVE
                    or not session.connected
                ):
                    raise RendererUnavailable("Waiting for the selected live output")
                self.require_live_output(session.renderer_id)
                return session, self._routes.deliver_live(
                    source, session.renderer_id, opening.position_ms
                )
            session = await self._ensure_session()
            while stream_id in self._opening:
                if self._refused is not None:
                    reason = self._routes.unplayable_reason(source, session.renderer_id)
                    if reason is not None:
                        detach(self._refused(stream_id, reason))
                        return None
                task = asyncio.create_task(
                    self._routes.deliver(source, session.renderer_id, opening.position_ms, stream_id)
                )
                opening.task = task
                try:
                    delivery = await task
                except asyncio.CancelledError:
                    if (
                        self._sender_task is not asyncio.current_task()
                        or opening.task is task
                    ):
                        raise
                    continue
                if opening.task is task:
                    return session, delivery
                delivery.release()
            return None
        finally:
            self._opening.pop(stream_id, None)

    async def _dispatch(self, op: str, *args) -> None:
        if op == "switch":
            stream_id, session = args
            delivery = self._switches.pop(stream_id)
            if self._session is not session:
                delivery.release()
                return
            self._release_streams()
            delivery.activate()
        elif op == "append":
            stream_id, source = args
            prepared = await self._prepare_append(stream_id, source)
            if prepared is None:
                return
            session, delivery = prepared
        if op in ("append", "switch"):
            self._streams[stream_id] = delivery
            self._taken_back = frozenset()
            send = session.set_source if op == "switch" else session.enqueue_source
            try:
                await send(
                    delivery.uri,
                    mime_type=delivery.mime_type,
                    source_token=to_source_token(stream_id),
                    start_offset_ms=delivery.start_offset_ms,
                    image=delivery.image,
                )
            except BaseException:
                self._release_streams(stream_id)
                raise
            return
        if op == "stop":
            await self._release(synthesize_stopped=True)
            return

        session = self._session
        if session is None:
            logger.debug("Dropping %s: no renderer session", op)
            return
        if op == "remove":
            # A continuous source can cross into another track while the command waits.
            stream_id, run = args
            self._release_streams(run.current.id if run else stream_id)
            await session.remove_source(to_source_token(run.token if run else stream_id))
        elif op == "clear_all":
            self._release_streams()
            await session.clear_queue()
        elif op == "pause":
            self._pause_requested = True
            await session.pause()
            run = self._music(self._last_state.stream_id)
            if run:
                await run.hold(True)
        elif op == "resume":
            self._pause_requested = False
            run = self._music(self._last_state.stream_id)
            if run and self._resume_at is not None:
                await self._replace_music(run, self._resume_at)
            elif self._resume_at is None:
                if run:
                    await run.hold(False)
                await session.resume()
            else:
                self._resume(self._resume_at)
        elif op == "seek":
            position, revision, selected = args
            stream_id = next(iter(self._streams), None)
            if revision != self._seek_revision or (selected is not None and selected != stream_id):
                return
            self._pending_music = None
            route = self._transcoded_route(stream_id)
            if route and route.music:
                if self._last_state.state in (
                    AudioGraphNodeState.FINISHED,
                    AudioGraphNodeState.ERROR,
                ):
                    return
                run = route.music
                target = route.seekable_position(position)
                if target is not None:
                    if self._last_state.state is AudioGraphNodeState.PAUSED:
                        self._hold_at(target)
                    else:
                        await self._replace_music(run, target)
            elif route is None and self._resume_at is not None:
                self._hold_at(position)
            elif route is None or self._interrupted is None:
                await session.seek(position)
            elif stream_id != self._announced:
                self._seek_once_announced = position
            else:
                self._seek_transcoded(route, position)
        elif op == "reconvert":
            self._reconvert()

    def _show_target(self, target: int) -> None:
        if (
            self._last_state.state is AudioGraphNodeState.PREPARING
            and self._last_state.position == target
        ):
            return
        self._publish(
            replace(
                self._last_state,
                state=AudioGraphNodeState.PREPARING,
                position=target,
                timestamp=time.monotonic_ns(),
            )
        )

    async def _replace_music(self, run: MusicRun, target: int) -> None:
        session = self._session
        item = run.current
        revision = self._seek_revision
        replacement = run.replacement(target)
        self._resume_at = None
        self._pending_music = run
        self._show_target(target)
        if not session.connected:
            return
        old = self._streams[item.id]
        sent_format = old.transcoded.sent_format()
        old.transcoded.close()
        try:
            self._preparing_music = asyncio.create_task(
                self._routes.deliver(item.source, session.renderer_id, target, item.id, replacement)
            )
            try:
                delivery = await self._preparing_music
            except asyncio.CancelledError:
                if revision == self._seek_revision:
                    raise
                return
            if (
                revision != self._seek_revision
                or session is not self._session
                or self._streams.get(item.id) is not old
            ):
                delivery.release()
                return
            if (
                delivery.transcoded
                and delivery.wanted == old.wanted
                and delivery.mime_type == old.mime_type
            ):
                delivery.transcoded.seek_format = sent_format
            self._streams[item.id] = delivery
            old.release()
            self._pending_music = None
            await session.set_source(
                delivery.uri,
                mime_type=delivery.mime_type,
                source_token=to_source_token(
                    replacement.token if self._music(item.id) else item.id
                ),
                start_offset_ms=delivery.start_offset_ms,
                image=delivery.image,
            )
        finally:
            self._preparing_music = None
            if revision == self._seek_revision:
                self._pending_music = None

    def _timeline_changed(self, run: MusicRun) -> None:
        if self._music(run.current.id) is not run or self._pending_music is run:
            return
        if run.rebuild:
            if run.current.id != self._last_state.stream_id:
                detach(self._handoff(run.current.id))
            elif self._last_state.state is AudioGraphNodeState.PAUSED:
                self._hold_at(self._last_state.position)
            else:
                self.seek(self._last_state.position_at(time.monotonic_ns()))
            return
        if run.deferred_finish and (run.ended or not run.joining):
            snapshot = run.take_finish()
            self._on_session_state(self._session, StateChange.PLAYBACK, snapshot)
            return
        if self._last_state.stream_id == run.current.id:
            before = run.current
            previous = self._last_state
            self._cross(run, run.frame)
            if before is not run.current:
                self._publish_crossing(run, previous)
            elif not run.joining and self._last_state.state is AudioGraphNodeState.STREAMING:
                detach(self._handoff(run.current.id))

    def _publish_crossing(self, run: MusicRun, state: StreamState) -> None:
        info = state.stream_info
        if info:
            info = replace(info, duration_ms=run.current.duration)
        position = run.relative_ms()
        if run.current.duration is not None:
            position = min(position, run.current.duration)
        self._publish(
            replace(
                state,
                stream_id=run.current.id,
                stream_info=info,
                position=position,
                timestamp=time.monotonic_ns(),
            )
        )

    def _cross(self, run: MusicRun, frame: int) -> None:
        state = self._last_state
        previous = run.current.id
        for item in run.advance(frame):
            delivery = self._streams.pop(previous)
            delivery.source = item.source
            delivery.begun_at_ms = 0
            self._streams = {item.id: delivery, **self._streams}
            self._announced = self._heard = previous = item.id
            self._session.playing_occurrence = (to_source_token(run.token), to_source_token(item.id))
            self._publish(
                StreamState(
                    AudioGraphNodeState.SOURCE_CHANGED,
                    timestamp=time.monotonic_ns(),
                    stream_id=item.id,
                    joined=item,
                )
            )
            if run.future and run.future[0].begin <= run.frame:
                self._publish_crossing(run, replace(state, joined=item))

    def _follow_conversion_settings(self, renderer_id: str) -> None:
        if renderer_id == self._held_renderer_id():
            for opening in self._opening.values():
                opening.cancel()
            self.reconvert()

    def reconvert(self) -> None:
        """Compare what is sent with the conversion settings again, and report
        what no longer matches through on_outdated()."""
        if self._session is not None:
            self._submit("reconvert")

    def _reconvert(self) -> None:
        """Have the owner send anew what the settings now ask for otherwise:
        the playing track from where it is, a paused one once it resumes."""
        renderer_id = self._held_renderer_id()
        if renderer_id is None or self._outdated is None:
            return
        if not self._session.connected or (
            self._pause_requested and self._last_state.state in PLAYING_STATES
        ):
            # Only a renderer report confirms where playback paused.
            self._reconvert_once_announced = True
            return
        outdated = {
            stream_id
            for stream_id, delivery in self._streams.items()
            if self._routes.outdated(delivery, renderer_id)
        }
        current = next(iter(self._streams), None)
        restart_at = None
        if current in outdated:
            if current != self._announced:
                self._reconvert_once_announced = True
                return
            outdated.remove(current)
            position_ms = self._restart_position(current)
            if self._last_state.state in PLAYING_STATES:
                restart_at = position_ms
            elif (
                self._last_state.state is AudioGraphNodeState.PAUSED
                and position_ms is not None
            ):
                self._hold_at(position_ms)
                return
        result = self._outdated(
            OutdatedStreams(
                None if restart_at is None else current,
                restart_at or 0,
                frozenset(outdated),
            )
        )
        if inspect.isawaitable(result):
            detach(result)

    def _restart_position(self, stream_id: int, lead_ms: int = 0) -> Optional[int]:
        """Where to play it again from; None when it cannot start there."""
        # Until it plays, a renderer may say 0 wherever it is to start.
        if self._heard != stream_id:
            position_ms = self._streams[stream_id].begun_at_ms
        else:
            at = time.monotonic_ns() + lead_ms * 1_000_000
            position_ms = self._last_state.position_at(at)
        route = self._transcoded_route(stream_id)
        if route is not None:
            return route.seekable_position(position_ms)
        info = self._last_state.stream_info
        if lead_ms and info and info.duration_ms and position_ms >= info.duration_ms:
            return None
        endless = info is None or info.duration_ms is None
        # A radio station has no place to start from but its present.
        return None if self._heard == stream_id and endless else position_ms

    def _transcoded_route(self, stream_id: Optional[int]) -> Optional[TranscodedRoute]:
        delivery = self._streams.get(stream_id)
        return delivery.transcoded if delivery is not None else None

    def _seek_transcoded(self, route: TranscodedRoute, target_ms: int) -> None:
        """Have the owner play the track again from there: a stream made as it
        is read has nowhere to seek to. One that has ended stays ended."""
        position_ms = route.seekable_position(target_ms)
        if position_ms is None:
            logger.info("This track's source cannot be sought")
            return
        if self._last_state.state in PLAYING_STATES:
            self._resume(position_ms)
            return
        if self._last_state.state is AudioGraphNodeState.PAUSED:
            self._hold_at(position_ms)

    def _hold_at(self, position_ms: int) -> None:
        """Stay paused, to be played again from there on resume."""
        self._resume_at = position_ms
        self._publish(
            replace(
                self._last_state,
                state=AudioGraphNodeState.PAUSED,
                position=position_ms,
                timestamp=time.monotonic_ns(),
            )
        )

    def _catch_up_as_announced(self) -> None:
        """Carry out what waited for the stream now announced."""
        if self._announced != next(iter(self._streams), None):
            return
        target_ms, self._seek_once_announced = self._seek_once_announced, None
        outdated, self._reconvert_once_announced = self._reconvert_once_announced, False
        if target_ms is not None:
            self._seek_transcoded(self._transcoded_route(self._announced), target_ms)
        elif outdated:
            self._reconvert()

    def retain_live_input(self, active: bool) -> None:
        self._live_input = active
        self._arm_release(self._last_state)

    def require_live_output(self, renderer_id: str) -> None:
        if not self._routes.delivers_live(renderer_id):
            raise OutputUnavailable(
                "This renderer needs an upgrade to play live PCM audio"
            )

    def _release_streams(self, stream_id: int | None = None) -> None:
        """Stop serving what was bound for one stream, or for all of them."""
        if stream_id is None or stream_id == next(iter(self._streams), None):
            self._rejoining = None
            if self._session:
                self._session.playing_occurrence = None
            self._resume_at = self._seek_once_announced = None
            self._reconvert_once_announced = False
            self._pause_requested = False
        if self._pending_music and (
            stream_id is None or stream_id == self._pending_music.current.id
        ):
            self._cancel_seek()
            self._pending_music = None
        for key in list(self._streams) if stream_id is None else [stream_id]:
            delivery = self._streams.pop(key, None)
            if delivery is not None:
                delivery.release()

    # ------------------------------------------------------------------
    # Session lifecycle

    @property
    def renderer_id(self) -> Optional[str]:
        return self._session.renderer_id if self._session is not None else None

    async def open(self, renderer_id: str, *, announce: bool = True) -> None:
        """Claim a renderer now rather than at the first command, raising if it
        refuses. ``announce=False`` withholds the claim from the pool's open
        hooks until :meth:`announce`, for one that may still be abandoned."""
        await self._claim(renderer_id, announce=announce)

    async def announce(self) -> None:
        """Tell the pool's open hooks this session is the output now."""
        if self._session is not None:
            await self._pool.announce(self._session)

    async def release(self) -> None:
        """Stop playback and drop the session, reporting STOPPED."""
        await self._release(synthesize_stopped=True)

    def _held_renderer_id(self) -> Optional[str]:
        if self._session is None or self._session.state is SessionState.CLOSED:
            return None
        return self._session.renderer_id

    async def _ensure_session(self) -> PlaybackSession:
        if self._held_renderer_id() is not None:
            return self._session
        renderer_id = self._registry.active_id()
        if renderer_id is None:
            raise RendererUnavailable("no renderer is connected")
        return await self._claim(renderer_id, announce=True)

    async def _claim(self, renderer_id: str, *, announce: bool) -> PlaybackSession:
        if self._before_claim is not None:
            await self._before_claim(renderer_id)
        session = await self._pool.open(renderer_id, announce=announce)
        session.on_state(self._on_session_state)
        session.on_closed(self._on_session_closed)
        session.on_suspended(self._on_session_suspended)
        session.on_resumed(self._on_session_resumed)
        self._session = session
        self._registry.session_claimed(renderer_id)
        logger.info("Claimed renderer %s for playback", renderer_id)
        return session

    async def _release(self, synthesize_stopped: bool) -> None:
        self._release_streams()
        self._cancel_release()
        session, self._session = self._session, None
        if session is not None:
            self._registry.session_released(session.renderer_id)
            await session.close(CloseReason.CLOSED_BY_SERVER)
        elif self._last_state.state not in PLAYING_STATES:
            # Nothing to stop, nor a stop owed by a resume given up.
            return
        if synthesize_stopped:
            self._publish(
                StreamState(
                    state=AudioGraphNodeState.STOPPED, timestamp=time.monotonic_ns()
                )
            )

    def _on_session_closed(self, session: PlaybackSession, reason: CloseReason) -> None:
        if session is not self._session:
            return  # a close we initiated; already detached
        self._release_streams()
        self._session = None
        self._registry.session_released(session.renderer_id)
        self._cancel_release()
        if reason in _QUIET_CLOSE_REASONS:
            return
        self._cancel_openings()
        if reason in _RESUMABLE_CLOSE_REASONS and self._resumable():
            position = self._last_state.position_at(time.monotonic_ns())
            logger.info(
                "Renderer session ended (%s) while playing; resuming at %d ms",
                reason.value,
                position,
            )
            self._resume(position)
            return
        logger.warning("Renderer session ended: %s", reason.value)
        self._publish(
            StreamState(
                state=AudioGraphNodeState.STOPPED,
                timestamp=time.monotonic_ns(),
                error=StreamError(
                    source=StreamErrorSource.AUDIO_OUTPUT,
                    message=f"renderer session ended ({reason.value})",
                ),
            )
        )
        self._notify_session_lost(reason)

    def _resumable(self) -> bool:
        """Whether playback cut short goes to on_interrupted(): only while it
        was playing, as a deliberate pause is not resumed."""
        return (
            self._interrupted is not None
            and self._last_state.state in PLAYING_STATES
        )

    def _resume(self, position: int) -> None:
        result = self._interrupted(position)
        if inspect.isawaitable(result):
            detach(result)

    def _resume_on_this_session(self) -> None:
        """A renderer setting stopped the track, and the session plays on.

        Nothing is published: the owner plays the track again on it. Until
        then the player holds where the track stopped, so a second
        interruption resumes from there too, and should nobody play again the
        idle release reports the stop."""
        now = time.monotonic_ns()
        position = self._last_state.position_at(now)
        logger.info(
            "A renderer setting stopped the track; resuming at %d ms", position
        )
        self._last_state = replace(
            self._last_state,
            state=AudioGraphNodeState.PREPARING,
            position=position,
            timestamp=now,
        )
        self._release_later(IDLE_RELEASE_TIMEOUT_S, synthesize=True)
        self._resume(position)

    # ------------------------------------------------------------------
    # State delivery

    def _dropped_by(self, snapshot: dict) -> frozenset[int]:
        """The streams a stop took with it. It names none, and one from before
        the first of them arrived, or from a graph at rest after it, took none."""
        if snapshot.get("playback_state") != "stopped":
            return frozenset()
        first = next(iter(self._streams), None)
        run = self._music(first)
        on_air = (
            first is not None
            and first == self._announced
            and self._last_state.state in (*PLAYING_STATES, AudioGraphNodeState.PAUSED)
            and not (run and run.deferred_finish)
        )
        return frozenset(self._streams if on_air or snapshot.get("interrupted") else ())

    def _take_back(self) -> None:
        """What was still on its way as the renderer stopped would start there."""
        runs = filter(None, map(self._music, self._streams))
        self._taken_back = frozenset(self._streams) | {run.token for run in runs}
        for stream_id in self._streams:
            self.remove(stream_id)
        self._release_streams()

    def _is_of_taken_back(self, stream_id: Optional[int], snapshot: dict) -> bool:
        """The renderer may forget the name of what it removes before it ends."""
        if stream_id is not None or not self._taken_back:
            return stream_id in self._taken_back
        error = to_error(snapshot.get("error"))
        return snapshot.get("playback_state") == "finished" or (
            error is not None and error.source is StreamErrorSource.HTTP_STREAM
        )

    def _on_session_state(
        self, session: PlaybackSession, change: StateChange, snapshot: dict
    ) -> None:
        if session is not self._session or change not in (
            StateChange.SNAPSHOT, StateChange.SOURCE, StateChange.PLAYBACK
        ):
            return
        stream_id = to_stream_id(snapshot.get("source_token"))
        if self._is_of_taken_back(stream_id, snapshot):
            return
        dropped = frozenset() if change is StateChange.SOURCE else self._dropped_by(snapshot)
        run = self._music(next(iter(self._streams), None))
        if change is StateChange.SNAPSHOT and run and self._rejoining is run:
            self._rejoining = None
            if stream_id is None and snapshot.get("playback_state") in ("finished", "error", "stopped"):
                stream_id = run.token
                snapshot = dict(snapshot, source_token=to_source_token(stream_id))
        if run and stream_id == run.token:
            if self._pending_music is run or self._resume_at is not None:
                return
            if change is StateChange.SOURCE and self._announced == run.current.id:
                return
            if change is not StateChange.SOURCE and snapshot.get("playback_state") == "finished":
                if run.joining and not run.ended:
                    run.defer_finish(snapshot)
                    return
                if run.future:
                    previous = self._last_state
                    self._cross(run, run.future[-1].begin)
                    self._publish_crossing(run, previous)
            if change is not StateChange.SOURCE and snapshot.get("position_valid") and run.rate:
                frame = snapshot.get("playout_frame")
                if frame is None:
                    frame = snapshot.get("position_ms", 0) * run.rate // 1000
                self._cross(run, frame)
            stream_id = run.current.id
            session.playing_occurrence = (to_source_token(run.token), to_source_token(stream_id))
            snapshot = dict(
                snapshot, source_token=to_source_token(stream_id), position_ms=run.relative_ms()
            )
        elif not dropped:
            if run and stream_id in (None, run.current.id):
                return
            if self._streams and stream_id is not None and stream_id not in self._streams:
                return
        if change in (StateChange.SOURCE, StateChange.SNAPSHOT) and stream_id in self._streams:
            # Gapless transitions do not send a remove command. Retire only
            # predecessors, keeping any already queued successor available.
            while (previous := next(iter(self._streams))) != stream_id:
                self._release_streams(previous)
        delivery = self._streams.get(stream_id)
        if delivery is not None:
            self._announced = stream_id
        route = delivery.live if delivery is not None else None
        if route is not None and change is StateChange.PLAYBACK:
            if snapshot.get("live_ready"):
                route.activate()
            if snapshot.get("playback_state") == "playing":
                if not route.feedback(
                    snapshot.get("position_ms", 0), snapshot.get("live_source_frame")
                ):
                    delivery.release()
                    self._resume(0)
                    return
        if change is StateChange.SOURCE:
            self._publish(
                StreamState(
                    state=AudioGraphNodeState.SOURCE_CHANGED,
                    position=delivery.begun_at_ms if delivery is not None else 0,
                    timestamp=time.monotonic_ns(),
                    stream_id=stream_id,
                )
            )
            return
        translated = from_snapshot(snapshot)
        if translated is None:
            return
        translated = replace(self._as_of_the_track(translated), dropped=dropped)
        if run and stream_id == run.current.id:
            if not snapshot.get("position_valid"):
                if translated.state is AudioGraphNodeState.STREAMING:
                    translated = replace(translated, state=AudioGraphNodeState.PREPARING)
                if translated.state in PLAYING_STATES and translated.stream_info is None:
                    translated = replace(translated, stream_info=self._last_state.stream_info)
            elif (
                change is StateChange.PLAYBACK
                and translated.state is self._last_state.state is AudioGraphNodeState.STREAMING
                and self._last_state.stream_id == stream_id
                and self._last_state.stream_info == translated.stream_info
            ):
                self._record(translated)
                return
        if (
            delivery is not None
            and translated.state is AudioGraphNodeState.PREPARING
            and stream_id != self._heard
            and not snapshot.get("position_valid")
        ):
            translated = replace(translated, position=delivery.begun_at_ms)
        # A snapshot need not name the stream; it is then the one already heard.
        if translated.stream_id is not None and translated.state in (
            AudioGraphNodeState.STREAMING,
            AudioGraphNodeState.PAUSED,
        ):
            self._heard = translated.stream_id
        if change is StateChange.SNAPSHOT:
            if (
                route is not None
                and not route.ready
                and translated.state in PLAYING_STATES
                and self._resumable()
            ):
                # Readiness is an event, absent from reconnect snapshots. If
                # it was lost with the control link, both ends would wait
                # forever. A fresh route repeats the hardware-ready handshake.
                delivery.release()
                self._resume(0)
                return
            if dropped:
                self._take_back()
            # At open this restates what we already report and publishing it
            # would be noise. On resume it is the only evidence of what the
            # renderer did while it was unreachable — those transitions were
            # dropped for want of anywhere to send them.
            if translated.state is self._last_state.state:
                self._record(translated)
            else:
                self._publish(translated)
            self._catch_up_as_announced()
            return
        if change is StateChange.PLAYBACK:
            if translated.interrupted and self._resumable():
                self._resume_on_this_session()
                return
            if dropped:
                self._take_back()
            self._publish(translated)
            self._catch_up_as_announced()

    def _as_of_the_track(self, state: StreamState) -> StreamState:
        route = self._transcoded_route(state.stream_id)
        if route is not None:
            state = route.seen_from_track(state)
        if self._resume_at is not None and state.state is AudioGraphNodeState.PAUSED:
            return replace(state, position=self._resume_at)
        return state

    def _on_session_resumed(self, session: PlaybackSession) -> None:
        if session is self._session and self._pending_music and self._resume_at is None:
            self.seek(self._last_state.position)

    def _on_session_suspended(self, session: PlaybackSession) -> None:
        """The link dropped mid-playback. The renderer is most likely playing
        on, and the session is held for its return, but we can no longer say
        what it is doing — so report a stall until the snapshot on resume
        settles it, rather than a position that keeps advancing on faith."""
        if session is not self._session:
            return
        self._rejoining = self._music(self._last_state.stream_id)
        if self._pending_music:
            self._cancel_seek()
        if self._last_state.state not in (
            AudioGraphNodeState.PREPARING,
            AudioGraphNodeState.STREAMING,
        ):
            return
        self._publish(
            replace(
                self._last_state,
                state=AudioGraphNodeState.PREPARING,
                # Frozen, or the stall rewinds to the last state change.
                position=self._last_state.position_at(time.monotonic_ns()),
                timestamp=time.monotonic_ns(),
            )
        )

    def _record(self, state: StreamState) -> None:
        """Take the state as current without telling the queue, which already
        believes this. The epoch is deliberately left alone: any release armed
        for the state we are in is still the right one, and bumping it would
        defuse that timer without arming another."""
        if state.state is AudioGraphNodeState.PAUSED:
            self._pause_requested = False
        self._last_state = state

    def _publish(self, state: StreamState) -> None:
        self._record(state)
        self._epoch += 1
        self._arm_release(state)
        self._monitor.push(state)

    # ------------------------------------------------------------------
    # Idle release

    def _arm_release(self, state: StreamState) -> None:
        if self._live_input:
            self._cancel_release()
        elif state.state is AudioGraphNodeState.PAUSED:
            self._release_later(PAUSE_RELEASE_TIMEOUT_S, synthesize=True)
        elif state.state in (
            AudioGraphNodeState.FINISHED,
            AudioGraphNodeState.STOPPED,
            AudioGraphNodeState.ERROR,
        ):
            self._release_later(IDLE_RELEASE_TIMEOUT_S, synthesize=False)
        else:
            self._cancel_release()

    def _release_later(self, delay: float, synthesize: bool) -> None:
        """Release the session after ``delay`` unless a state is published
        first; ``synthesize`` reports a STOPPED nobody was told of yet."""
        self._cancel_release()
        if self._session is None:
            return
        self._release_task = asyncio.get_running_loop().create_task(
            self._release_after(delay, self._epoch, synthesize)
        )

    async def _release_after(self, delay: float, epoch: int, synthesize: bool) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if epoch != self._epoch or self._session is None:
            return
        # This task is done waiting; _release must not cancel it mid-close.
        self._release_task = None
        if self._opening:
            self._release_later(delay, synthesize)
            return
        logger.info("Releasing idle renderer session")
        await self._release(synthesize_stopped=synthesize)
        self._notify_session_lost(None)

    def _notify_session_lost(self, reason: Optional[CloseReason]) -> None:
        if self._session_lost is None:
            return
        result = self._session_lost(reason)
        if inspect.isawaitable(result):
            detach(result)

    def _cancel_release(self) -> None:
        if self._release_task is not None:
            self._release_task.cancel()
            self._release_task = None
