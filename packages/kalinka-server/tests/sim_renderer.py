"""A renderer on the far end of a fake wire.

Plays the part the kalinka-renderer binary plays in production: registers with
the registry, accepts one session at a time, and answers playback commands with
the same protobuf state messages the real NativePlayer emits — delivered
through the real SessionPool, so tests exercise the whole server-side path
(pool routing, snapshot merging, RendererPlayer translation, play queue).

The simulated graph mirrors the native one's observable behaviour: enqueueing
onto an idle player starts it (SourceChanged -> preparing -> playing, the
format riding on every state once the decoder knows it), removing the current
source hands over to the next queued one or finishes, clearing finishes.
Playback never advances on its own — a test moves it with finish_current().
"""

from __future__ import annotations

from typing import Optional

from kalinka_plugin_sdk.direct_playback import OutputCapabilities
from kalinka_server.media_formats import PlayableFormats
from kalinka_server.renderer_capabilities import DspCapabilities, RendererCapabilities
from kalinka_server.audio_proto import audio_pb2
from kalinka_server.renderer_proto import renderer_pb2 as pb
from kalinka_server.renderer_registry import RendererRegistry
from kalinka_server.renderer_sessions import SessionPool
from kalinka_server.renderer_state import StateChange

SAMPLE_RATE = 44100
CHANNELS = 2
BITS_PER_SAMPLE = 16
# Long enough that the play queue's prefetch timer never fires mid-test.
DURATION_MS = 300000

_NOW_UNIX_MS = 1700000000000


def dsd_conversion() -> audio_pb2.SignalPath:
    """The signal path a renderer converting DSD64 to PCM reports."""
    path = audio_pb2.SignalPath(latency_ms=0.3)
    path.steps.add(
        kind="dsd_to_pcm",
        name="DSD to PCM",
        summary="DSD64 to 176.4 kHz, 30 kHz filter",
    )
    path.steps.add(kind="dsd_gain", name="DSD gain", summary="+2.8 dB")
    path.steps.add(kind="dither", name="Dither", summary="TPDF at 24 bits")
    return path


def clipping(clipped_samples: int, source_token: Optional[str]) -> pb.PlaybackEvent:
    """The DSP clamped `clipped_samples` of `source_token` since it began; None
    leaves the event about no source."""
    event = pb.PlaybackEvent(at_unix_ms=_NOW_UNIX_MS)
    if source_token is not None:
        event.source_token = source_token
    event.clipping.clipped_samples = clipped_samples
    return event


def of_a_newer_kind(source_token: Optional[str]) -> pb.PlaybackEvent:
    """An event of a kind this protocol lacks, as a newer renderer sends it."""
    event = pb.PlaybackEvent(at_unix_ms=_NOW_UNIX_MS)
    if source_token is not None:
        event.source_token = source_token
    # Kind field 99, a message holding 5 in its field 1.
    newer_kind = b"\x9a\x06\x02\x08\x05"
    return pb.PlaybackEvent.FromString(event.SerializeToString() + newer_kind)


class SimRenderer:
    RENDERER_ID = "sim-renderer"

    def __init__(
        self,
        registry: RendererRegistry,
        pool: SessionPool,
        renderer_id: Optional[str] = None,
    ):
        if renderer_id is not None:
            self.RENDERER_ID = renderer_id
        self.registry = registry
        self.pool = pool
        self.session_id: Optional[str] = None
        self.current: Optional[str] = None  # source token
        # The graph rests in FINISHED after a source runs out, not STOPPED.
        self.finished = False
        # The graph carries a format into later states; a new source has none.
        self.format_known = False
        # Clear it to play a dropped link: the graph runs on, but state has
        # nowhere to go and the renderer drops it rather than queueing it.
        self.linked = True
        # Clear it to play a renderer from before PlaybackStateChanged.interrupted.
        self.reports_interruptions = True
        self.queued: list[str] = []
        self.start_offsets: dict[str, int] = {}
        #: None for a source without an end, such as a radio station.
        self.duration_ms: Optional[int] = DURATION_MS
        #: While set, a source started stays in PREPARING.
        self.buffering = False
        self.position_ms = 0
        self.commands: list[pb.Command] = []
        self.volume = 40
        self.volume_supported = True
        self.volume_backend = pb.VOLUME_BACKEND_HARDWARE
        self.config_updates: list[dict] = []
        self.volume_policies: list[bool] = []
        # Set accept=False to play a renderer another Core already holds.
        self.accept = True
        self.busy_owner = "another-core"
        # A RendererConfigService to answer config updates through; without it
        # updates are recorded but never acknowledged (the caller times out).
        self.configs = None
        # What Hello says it can play; None plays a renderer too old to say.
        self.music_pcm = 0
        self.music_history_by_rate = ()
        self.capabilities: Optional[OutputCapabilities] = OutputCapabilities(
            dsd=False
        )
        # What Hello says its DSP can do; None plays a renderer too old to say.
        self.dsp: Optional[DspCapabilities] = None
        # What Hello says it decodes; empty plays a renderer too old to list it.
        self.formats = PlayableFormats()
        # Whether Hello says it sends Levels, and whether it is asked to now.
        self.levels = False
        self.spectrum = False
        self.metering = False
        #: Whether metering includes the spectrum.
        self.metering_spectrum = False
        # Rides on every state that knows the format; None plays a renderer
        # that leaves the samples as decoded, or predates signal paths.
        self.signal_path: Optional[audio_pb2.SignalPath] = None
        self._message_id = 0
        # The address this renderer reached the server on, as the ws handler
        # records it; content URLs are minted against it.
        self.server_addr: Optional[tuple[str, int]] = ("192.0.2.10", 8000)

    def connect(self, compatible: bool = True) -> None:
        self.registry.register(
            renderer_id=self.RENDERER_ID,
            instance_id="sim-instance",
            friendly_name="Sim Renderer",
            software_version="0.0.0",
            kind="native",
            platform={},
            session=self,
            compatible=compatible,
            server_addr=self.server_addr,
            capabilities=self._capabilities(),
        )

    def _capabilities(self) -> Optional[RendererCapabilities]:
        if self.capabilities is None:
            return None
        return RendererCapabilities(
            output=self.capabilities,
            music_pcm=self.music_pcm,
            music_history_by_rate=self.music_history_by_rate,
            dsp=self.dsp,
            levels=self.levels,
            spectrum=self.spectrum,
            formats=self.formats,
        )

    # ------------------------------------------------------------------
    # The ws-session surface the pool drives

    async def send_session_open(
        self,
        session_id: str,
        force_fixed_output: bool = False,
    ) -> None:
        self.volume_policies.append(force_fixed_output)
        if not self.accept:
            self.pool.handle_open_result(
                self.RENDERER_ID,
                session_id=session_id,
                accepted=False,
                busy=True,
                detail="another playback session is running",
                owner_server_id=self.busy_owner,
            )
            return
        self.session_id = session_id
        self.pool.handle_open_result(
            self.RENDERER_ID,
            session_id=session_id,
            accepted=True,
            busy=False,
            detail="",
            owner_server_id="",
        )
        self._send(StateChange.SNAPSHOT, self._snapshot())

    async def send_session_close(self, session_id: str, reason) -> None:
        if session_id == self.session_id:
            self.session_id = None
            self.current = None
            self.queued.clear()
            self.position_ms = 0

    async def send_command(self, session_id: str, command: pb.Command) -> None:
        if not self.linked:
            # A dropped link's socket takes nothing more.
            raise ConnectionError("link down")
        copied = pb.Command()
        copied.CopyFrom(command)
        self.commands.append(copied)
        op = command.WhichOneof("op")
        if op == "enqueue_source":
            self._enqueue(command.enqueue_source.source)
        elif op == "set_source":
            displaced = list(self.queued)
            if self.current is not None:
                displaced.append(self.current)
            self._enqueue(command.set_source.source)
            for token in displaced:
                self._remove(token)
        elif op == "remove_source":
            self._remove(command.remove_source.source_token)
        elif op == "clear_queue":
            self.queued.clear()
            had_current, self.current = self.current is not None, None
            if had_current:
                self._emit_state(pb.PLAYBACK_STATE_FINISHED, None)
        elif op == "pause":
            if self.current is not None:
                self._emit_state(pb.PLAYBACK_STATE_PAUSED, self.current)
        elif op == "resume":
            if self.current is not None:
                self._emit_state(pb.PLAYBACK_STATE_PLAYING, self.current)
        elif op == "stop":
            self.queued.clear()
            had_current, self.current = self.current is not None, None
            if had_current:
                self._emit_state(pb.PLAYBACK_STATE_STOPPED, None)
        elif op == "seek":
            if self.current is not None:
                # The native pipeline re-buffers on seek.
                self.position_ms = command.seek.position_ms
                self._emit_state(pb.PLAYBACK_STATE_PREPARING, self.current)
                self._emit_state(pb.PLAYBACK_STATE_PLAYING, self.current)
        elif op == "set_volume":
            self.volume = min(command.set_volume.percent, 100)
            changed = pb.VolumeChanged()
            self._fill_volume(changed.volume)
            self._send(StateChange.VOLUME, changed)
        elif op == "request_snapshot":
            self._send(StateChange.SNAPSHOT, self._snapshot())
        elif op == "meter_levels":
            self.metering = command.meter_levels.enabled
            self.metering_spectrum = command.meter_levels.spectrum

    def next_message_id(self) -> int:
        self._message_id += 1
        return self._message_id

    async def send_config_update(self, message_id: int, changes: dict) -> None:
        self.config_updates.append(dict(changes))
        if self.configs is None:
            return
        result = pb.ConfigResult()
        for path, value in changes.items():
            outcome = result.outcomes.add()
            outcome.path = path
            outcome.applied = True
            outcome.value = str(value)
        self.configs.handle_reply(self.RENDERER_ID, self, message_id, result)

    async def replace(self) -> None:
        pass

    # ------------------------------------------------------------------
    # Test controls

    def finish_current(self) -> None:
        """The current track runs to its end."""
        ended, self.current = self.current, None
        if ended is None:
            return
        if self.queued:
            self._start(self.queued.pop(0))
        else:
            self.finished = True
            self._emit_state(pb.PLAYBACK_STATE_FINISHED, ended)

    def announce_capabilities(self, capabilities: OutputCapabilities) -> None:
        """What it can play changed, as its CapabilitiesChanged says."""
        self.capabilities = capabilities
        self.registry.update_capabilities(
            self.RENDERER_ID, self, self._capabilities()
        )

    def report_event(self, event: pb.PlaybackEvent) -> None:
        """Something happened during its playback, as `event` says."""
        if self.session_id is None or not self.linked:
            return
        self.pool.handle_playback_event(
            self.RENDERER_ID, session_id=self.session_id, message=event
        )

    def report_levels(self, levels: pb.Levels) -> None:
        """Levels measured as `levels` says, sent whether asked for or not."""
        if self.session_id is None or not self.linked:
            return
        self.pool.handle_levels(
            self.RENDERER_ID, session_id=self.session_id, message=levels
        )

    def report_position(self, position_ms: int) -> None:
        """The current track has reached position_ms."""
        self.position_ms = position_ms
        if self.current is not None:
            self._emit_state(pb.PLAYBACK_STATE_PLAYING, self.current)

    def switch_unreported(self) -> None:
        """The current track runs into the queued one, and of the new one only
        the switch has been reported yet."""
        previous, self.current = self.current, self.queued.pop(0)
        self.position_ms = self.start_offsets.get(self.current, 0)
        self._report_switch(previous)

    def rebuild(self, *, resumable: bool = True) -> None:
        """A setting that rebuilds the graph is applied, as a new output device
        is: every source is dropped, the session stays, and the one STOPPED
        says so when a source was on air. Fixed output is not ``resumable``:
        its STOPPED is plain, as full level waits for someone to press play."""
        on_air = self.current is not None
        self.current = None
        self.queued.clear()
        self.finished = False
        self.format_known = False
        state = pb.PlaybackStateChanged()
        state.state = pb.PLAYBACK_STATE_STOPPED
        state.interrupted = on_air and resumable and self.reports_interruptions
        state.at_unix_ms = _NOW_UNIX_MS
        self._send(StateChange.PLAYBACK, state)

    def drop_link(self) -> None:
        """The link drops; the renderer keeps its session and plays on."""
        self.linked = False
        self.registry.disconnect(self.RENDERER_ID, self, clean=False)
        self.pool.suspend(self.RENDERER_ID, self)

    async def relink(self) -> None:
        """The link comes back, and Hello reports the session it kept."""
        self.linked = True
        self.connect()
        await self.pool.reconcile(
            renderer_id=self.RENDERER_ID,
            reported_session_id=self.session_id or "",
            reported_owner_server_id=self.pool.server_id,
            ws_session=self,
        )

    async def restart(self) -> None:
        """The renderer reboots mid-session: its link drops, and it comes back
        a fresh instance with nothing playing and no session of its own."""
        self.linked = False
        self.registry.disconnect(self.RENDERER_ID, self, clean=False)
        self.pool.suspend(self.RENDERER_ID, self)
        self.session_id = None
        self.current = None
        self.queued.clear()
        self.position_ms = 0
        self.finished = False
        self.linked = True
        self.connect()
        await self.pool.reconcile(
            renderer_id=self.RENDERER_ID,
            reported_session_id="",
            reported_owner_server_id=self.pool.server_id,
            ws_session=self,
        )

    def fail_current(
        self, message: str = "http error", source=pb.ERROR_SOURCE_HTTP_STREAM
    ) -> None:
        """The current track's stream, or another ``source``, breaks mid-play."""
        failed, self.current = self.current, None
        state = pb.PlaybackStateChanged()
        state.state = pb.PLAYBACK_STATE_ERROR
        state.position_ms = self.position_ms
        state.position_valid = False
        if failed is not None:
            state.source_token = failed
        state.error.source = source
        state.error.message = message
        state.at_unix_ms = _NOW_UNIX_MS
        self._send(StateChange.PLAYBACK, state)

    # ------------------------------------------------------------------
    # The simulated graph

    def _enqueue(self, source: pb.Source) -> None:
        token = source.source_token
        self.start_offsets[token] = source.start_offset_ms
        if self.current is None:
            self._start(token)
        else:
            self.queued.append(token)

    def _remove(self, token: str) -> None:
        if token == self.current:
            self.current = None
            if self.queued:
                self._start(self.queued.pop(0))
            else:
                self._emit_state(pb.PLAYBACK_STATE_FINISHED, token)
        elif token in self.queued:
            self.queued.remove(token)

    def _start(self, token: str) -> None:
        previous, self.current = self.current, token
        self.finished = False
        # 0 until the decoder has the format, wherever it was told to begin.
        self.position_ms = 0
        self._report_switch(previous)
        self.format_known = False
        self._emit_state(pb.PLAYBACK_STATE_PREPARING, token)
        if self.buffering:
            return
        self.position_ms = self.start_offsets.get(token, 0)
        self.format_known = True
        self._emit_state(pb.PLAYBACK_STATE_PLAYING, token)

    def _report_switch(self, previous: Optional[str]) -> None:
        changed = pb.SourceChanged()
        changed.source_token = self.current
        if previous is not None:
            changed.previous_source_token = previous
        changed.at_unix_ms = _NOW_UNIX_MS
        self._send(StateChange.SOURCE, changed)

    def _fill_format(self, out: audio_pb2.AudioFormat) -> None:
        out.sample_rate_hz = SAMPLE_RATE
        out.channels = CHANNELS
        out.bits_per_sample = BITS_PER_SAMPLE
        out.sample_format = "S16_LE"

    def _fill_device_info(self, out: pb.DeviceInfo) -> None:
        self._fill_format(out.format)
        out.access = pb.DEVICE_ACCESS_EXCLUSIVE

    def _fill_signal_path(self, out) -> None:
        if self.signal_path is not None:
            out.signal_path.CopyFrom(self.signal_path)

    def _emit_state(self, state_value, token: Optional[str], frame=None) -> None:
        state = pb.PlaybackStateChanged()
        state.state = state_value
        if frame is not None:
            state.playout.frame = frame
        if self.format_known:
            self._fill_format(state.format)
            self._fill_device_info(state.device_info)
            self._fill_signal_path(state)
            if self.duration_ms is not None:
                state.duration_ms = self.duration_ms
        state.position_ms = self.position_ms
        state.position_valid = state_value in (
            pb.PLAYBACK_STATE_PLAYING,
            pb.PLAYBACK_STATE_PAUSED,
        )
        if token is not None:
            state.source_token = token
        state.at_unix_ms = _NOW_UNIX_MS
        self._send(StateChange.PLAYBACK, state)

    def _snapshot(self) -> pb.StateSnapshot:
        snapshot = pb.StateSnapshot()
        if self.current is not None:
            if self.music_pcm:
                snapshot.current_source.source_token = self.current
            snapshot.playback_state = pb.PLAYBACK_STATE_PLAYING
        elif self.finished:
            snapshot.playback_state = pb.PLAYBACK_STATE_FINISHED
        else:
            snapshot.playback_state = pb.PLAYBACK_STATE_STOPPED
        snapshot.position_ms = self.position_ms
        snapshot.position_valid = self.current is not None
        snapshot.captured_at_unix_ms = _NOW_UNIX_MS
        if self.format_known:
            self._fill_format(snapshot.format)
            self._fill_device_info(snapshot.device_info)
            self._fill_signal_path(snapshot)
            if self.duration_ms is not None:
                snapshot.duration_ms = self.duration_ms
        self._fill_volume(snapshot.volume)
        return snapshot

    def turn_knob(self, percent: int) -> None:
        """The volume changed on the renderer's host, not by a command."""
        self.volume = percent
        changed = pb.VolumeChanged(external=True)
        self._fill_volume(changed.volume)
        self._send(StateChange.VOLUME, changed)

    def _fill_volume(self, out: pb.VolumeState) -> None:
        out.supported = self.volume_supported
        out.current = self.volume
        out.max = 100
        out.backend = (
            self.volume_backend if self.volume_supported else pb.VOLUME_BACKEND_NONE
        )

    def _send(self, change: StateChange, message) -> None:
        if self.session_id is None or not self.linked:
            return
        self.pool.handle_state(
            self.RENDERER_ID,
            session_id=self.session_id,
            change=change,
            message=message,
        )
