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
from dataclasses import replace
from typing import Any, Awaitable, Callable, Optional

from kalinka_plugin_sdk.direct_playback import OutputUnavailable
from kalinka_plugin_sdk.inputmodule import DirectUrl, DiscImage, TrackSource
from kalinka_plugin_sdk.live_audio import LiveAudioRef

from .config_model import KalinkaConfig
from .content_urls import content_url
from .live_audio import LiveAudioRegistry, LiveRoute, route_url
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
from .repackaged_sources import RepackagedSources, repackaged_url
from .source_delivery import playable_image, repackaged_format, unplayable_reason
from .stream_state import (
    AudioGraphNodeState,
    StateMonitor,
    StreamError,
    StreamErrorSource,
    StreamState,
    from_snapshot,
    to_source_token,
    to_stream_id,
)
from .tasks import detach

logger = logging.getLogger(__name__.split(".")[-1])

# How long a finished / stopped / errored session is held before release, so an
# auto-advance that is still resolving the next URL does not reopen every time.
IDLE_RELEASE_TIMEOUT_S = 15.0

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
    ):
        self._config = config
        self._live_audio = live_audio
        self._live_routes: dict[int, LiveRoute] = {}
        # Without it every source goes out in the container it came in.
        self._repackaged = repackaged
        # By id alone: the registry drops a route nobody retired, and all
        # that it kept of the track goes with it.
        self._repackaged_routes: dict[int, str] = {}
        self._live_input = False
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
        # What each live stream was addressed as — minted per renderer, here.
        self._streams: dict[int, tuple[str, Optional[DiscImage]]] = {}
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
        return stream[0] if stream else None

    def stream_image(self, stream_id: Optional[int]) -> Optional[DiscImage]:
        """The disc fetched for this stream, when the renderer took that option."""
        stream = self._streams.get(stream_id) if stream_id is not None else None
        return stream[1] if stream else None

    def unplayable_reason(self, source: TrackSource) -> Optional[str]:
        """Why the renderer an append would go to cannot play ``source``, fit
        for the user; None when it can, or when none is there to ask."""
        renderer_id = self._held_renderer_id() or self._registry.active_id()
        record = self._registry.get(renderer_id) if renderer_id else None
        if record is None or self._repackaged_format(source, renderer_id):
            return None
        return unplayable_reason(source, record)

    def on_interrupted(self, callback: Callable[[int], Any]) -> None:
        """Called with the position when playback was cut short but the
        renderer can play again. An async callback runs on its own; an owner
        that cannot play the track again says so with decline_resume()."""
        self._interrupted = callback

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

    def append(
        self, stream_id: int, source: TrackSource, start_offset_ms: int = 0
    ) -> None:
        """start_offset_ms starts the source partway in, without a seek."""
        self._submit("append", stream_id, source, start_offset_ms)

    def remove(self, stream_id: int) -> None:
        self._submit("remove", stream_id)

    def clear_all(self) -> None:
        self._submit("clear_all")

    def pause(self) -> None:
        self._submit("pause")

    def resume(self) -> None:
        self._submit("resume")

    def stop(self) -> None:
        self._submit("stop")

    def seek(self, position_ms: int) -> int:
        self._submit("seek", position_ms)
        # Echo the target; the reached position comes back as state.
        return position_ms

    async def shutdown(self) -> None:
        """Drop the session and stop the sender; the monitor is the caller's."""
        self._retire_routes()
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

    async def _dispatch(self, op: str, *args) -> None:
        if op == "append":
            stream_id, source, start_offset_ms = args
            if isinstance(source.source, LiveAudioRef):
                session = self._session
                if (
                    session is None
                    or session.state is not SessionState.ACTIVE
                    or not session.connected
                ):
                    raise RendererUnavailable("Waiting for the selected live output")
                self.require_live_output(session.renderer_id)
                record = self._registry.get(session.renderer_id)
                route = self._live_audio.bind(source.source, source.live_policy)
                self._live_routes[stream_id] = route
                uri = route_url(record.server_addr, route)
                mime_type = source.format or ""
                image = None
            else:
                session = await self._ensure_session()
                uri, mime_type, image = self._deliver(stream_id, source, session.renderer_id)
            # The renderer can announce the source before enqueue returns.
            self._streams[stream_id] = (uri, image)
            try:
                await session.enqueue_source(
                    uri,
                    mime_type=mime_type,
                    source_token=to_source_token(stream_id),
                    start_offset_ms=start_offset_ms,
                    image=image,
                )
            except BaseException:
                self._retire_routes(stream_id)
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
            self._retire_routes(args[0])
            await session.remove_source(to_source_token(args[0]))
        elif op == "clear_all":
            self._retire_routes()
            await session.clear_queue()
        elif op == "pause":
            await session.pause()
        elif op == "resume":
            await session.resume()
        elif op == "seek":
            await session.seek(args[0])

    def retain_live_input(self, active: bool) -> None:
        self._live_input = active
        self._arm_release(self._last_state)

    def require_live_output(self, renderer_id: str) -> None:
        record = self._registry.get(renderer_id)
        if (
            self._live_audio is None
            or record is None
            or not record.server_addr
            or record.capabilities is None
            or record.capabilities.output.live_pcm < 1
        ):
            raise OutputUnavailable(
                "This renderer needs an upgrade to play live PCM audio"
            )

    def _retire_live(self, stream_id: int | None = None) -> None:
        ids = list(self._live_routes) if stream_id is None else [stream_id]
        for key in ids:
            route = self._live_routes.pop(key, None)
            if route is not None:
                self._live_audio.retire(route)

    def _retire_routes(self, stream_id: int | None = None) -> None:
        """Stop serving what was bound for one stream, or for all of them."""
        if stream_id is None:
            self._streams.clear()
        else:
            self._streams.pop(stream_id, None)
        self._retire_live(stream_id)
        ids = list(self._repackaged_routes) if stream_id is None else [stream_id]
        for key in ids:
            route_id = self._repackaged_routes.pop(key, None)
            if route_id is not None:
                self._repackaged.retire(route_id)

    def _repackaged_format(self, source: TrackSource, renderer_id: str) -> Optional[str]:
        record = self._registry.get(renderer_id)
        if self._repackaged is None or record is None or record.server_addr is None:
            return None
        return repackaged_format(source, record)

    def _deliver(
        self, stream_id: int, source: TrackSource, renderer_id: str
    ) -> tuple[str, str, Optional[DiscImage]]:
        """Where this renderer fetches the source, and in what container: its
        own, unless the renderer needs it in another this server can serve."""
        record = self._registry.get(renderer_id)
        if record is not None and record.server_addr is not None:
            image = playable_image(source, record)
            if image is not None:
                return (
                    content_url(record.server_addr, image.asset.module, image.asset.asset_id),
                    image.format,
                    image,
                )
        container = self._repackaged_format(source, renderer_id)
        if container is None:
            return self._resolve_uri(source, renderer_id), source.format or "", None
        route_id = self._repackaged.bind(source).id
        self._repackaged_routes[stream_id] = route_id
        server_addr = self._registry.get(renderer_id).server_addr
        return repackaged_url(server_addr, route_id), container, None

    def _resolve_uri(self, source: TrackSource, renderer_id: str) -> str:
        """The URI this renderer should fetch the source from.

        A ModuleAsset is served by us, so it is addressed at the very address
        this renderer dialed to register — the one address it is known to
        reach. A DirectUrl is the module's own and goes out untouched.
        """
        if isinstance(source.source, DirectUrl):
            return source.source.url

        record = self._registry.get(renderer_id)
        if record is None or record.server_addr is None:
            raise RendererUnavailable(
                f"renderer {renderer_id} has no server address to serve content on"
            )
        return content_url(
            record.server_addr, source.source.module, source.source.asset_id
        )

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
        self._session = session
        self._registry.session_claimed(renderer_id)
        logger.info("Claimed renderer %s for playback", renderer_id)
        return session

    async def _release(self, synthesize_stopped: bool) -> None:
        self._retire_routes()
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
        self._retire_routes()
        self._session = None
        self._registry.session_released(session.renderer_id)
        self._cancel_release()
        if reason in _QUIET_CLOSE_REASONS:
            return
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

    def _on_session_state(
        self, session: PlaybackSession, change: StateChange, snapshot: dict
    ) -> None:
        if session is not self._session:
            return
        stream_id = to_stream_id(snapshot.get("source_token"))
        if change in (StateChange.SOURCE, StateChange.SNAPSHOT) and stream_id in self._streams:
            # Gapless transitions do not send a remove command. Retire only
            # predecessors, keeping any already queued successor available.
            while (previous := next(iter(self._streams))) != stream_id:
                self._retire_routes(previous)
        route = self._live_routes.get(stream_id)
        if route is not None and change is StateChange.PLAYBACK:
            if snapshot.get("live_ready"):
                route.activate()
            if snapshot.get("playback_state") == "playing":
                if not route.feedback(
                    snapshot.get("position_ms", 0), snapshot.get("live_source_frame")
                ):
                    self._retire_live(stream_id)
                    self._resume(0)
                    return
        if change is StateChange.SOURCE:
            self._publish(
                StreamState(
                    state=AudioGraphNodeState.SOURCE_CHANGED,
                    timestamp=time.monotonic_ns(),
                    stream_id=stream_id,
                )
            )
            return
        translated = from_snapshot(snapshot)
        if translated is None:
            return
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
                self._retire_live(stream_id)
                self._resume(0)
                return
            # At open this restates what we already report and publishing it
            # would be noise. On resume it is the only evidence of what the
            # renderer did while it was unreachable — those transitions were
            # dropped for want of anywhere to send them.
            if translated.state is self._last_state.state:
                self._record(translated)
            else:
                self._publish(translated)
            return
        if change is StateChange.PLAYBACK:
            if translated.interrupted and self._resumable():
                self._resume_on_this_session()
                return
            self._publish(translated)

    def _on_session_suspended(self, session: PlaybackSession) -> None:
        """The link dropped mid-playback. The renderer is most likely playing
        on, and the session is held for its return, but we can no longer say
        what it is doing — so report a stall until the snapshot on resume
        settles it, rather than a position that keeps advancing on faith."""
        if session is not self._session:
            return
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
