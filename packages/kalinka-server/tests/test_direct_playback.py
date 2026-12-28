"""A plugin playing on the renderer outside the play queue, end to end against
a simulated renderer: the takeover, the queue taking it back, and what
clients and the plugin are told along the way."""

import asyncio
import json
import time
from unittest.mock import Mock

import pytest
from kalinka_eventbus import EventBus
from kalinka_plugin_sdk import EventEmitter
from kalinka_plugin_sdk.datamodel import (
    Album,
    DeviceVolume,
    EntityId,
    EntityType,
    PlaybackControl,
    PlaybackMode,
    PlaybackState,
    PlayerStateEnum,
)
from kalinka_plugin_sdk.direct_playback import (
    HoldEnded,
    OutputCapabilities,
    OutputUnavailable,
    RevokeReason,
    TransportKind,
)
from kalinka_plugin_sdk.events import (
    PlaybackControlChangedEvent,
    PlaybackEventReport,
    PlaybackStateChangedEvent,
    PlayQueueEvent,
    PlayQueueEventType,
    PlayQueueState,
)
from kalinka_plugin_sdk.ext_device_events import (
    ExtDeviceEvent,
    ExtDeviceEventType,
    ExtDeviceState,
    VolumeChangedEvent,
)
from kalinka_plugin_sdk.inputmodule import DirectUrl, Track, TrackSource
from kalinka_server import renderer_player, state_keeper
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.direct_playback import DirectPlaybackService
from kalinka_server.external_playback import ExternalPlaybackService
from kalinka_server.output_capabilities import OutputCapabilityTracker
from kalinka_server.playback_arbiter import PlaybackArbiter
from kalinka_server.playback_events import PlaybackEventRelay
from kalinka_server.playback_view import token_to_play_id
from kalinka_server.playqueue import PlayQueueImpl
from kalinka_server.renderer_output_device import RendererVolumeDevice
from kalinka_server.renderer_player import OutdatedStreams
from kalinka_server.renderer_registry import RendererRegistry
from kalinka_server.renderer_sessions import RendererBusy, SessionPool
from kalinka_server.renderer_test_tone import TonePlayer
from kalinka_plugin_sdk.live_audio import PcmFormat
from kalinka_server.live_audio import LiveAudioRegistry

from tests.fake_track_sources import FakeTrackSources, example_source, example_track
from tests.sim_renderer import DURATION_MS, SimRenderer, clipping

SETTLE_S = 0.2
CONNECT_URL = "https://streaming.qobuz.test/111"


def _connect_track(track_id: str = "111") -> tuple[TrackSource, Track]:
    entity = EntityId(id=track_id, type=EntityType.TRACK, source="qobuz")
    track = Track(
        id=entity,
        title="Connect song",
        duration=240,
        album=Album(id=entity, title="Connect album"),
    )
    source = TrackSource(
        source=DirectUrl(url=f"https://streaming.qobuz.test/{track_id}"),
        format="audio/flac",
    )
    return source, track


class Listener:
    def __init__(self):
        self.states: list[PlaybackState] = []
        self.finished = 0
        self.started_next = []
        self.commands = []
        self.revoked: list[RevokeReason] = []
        self.volumes: list[DeviceVolume] = []

    def on_state(self, state):
        self.states.append(state)

    def on_finished(self):
        self.finished += 1

    def on_next_started(self, track):
        self.started_next.append(track)

    def on_command(self, request):
        self.commands.append(request)

    def on_revoked(self, reason):
        self.revoked.append(reason)

    def on_volume(self, volume):
        self.volumes.append(volume)


class CapabilitiesListener:
    def __init__(self):
        self.told: list[OutputCapabilities] = []

    async def on_output_capabilities(self, capabilities):
        self.told.append(capabilities)


class FakeRouter:
    def __init__(self, device=None):
        self.device = device

    def current(self):
        return self.device


@pytest.fixture
def renderer():
    registry = RendererRegistry(offline_timeout_s=30.0)
    pool = SessionPool(registry, "test-server-id")
    registry.set_on_removed(pool.handle_renderer_removed)
    sim = SimRenderer(registry, pool)
    sim.connect()
    return sim


@pytest.fixture
def emitter():
    return Mock(spec=EventEmitter)


@pytest.fixture
def arbiter(emitter):
    return PlaybackArbiter(emitter)


@pytest.fixture
def sources():
    return FakeTrackSources()


@pytest.fixture
async def queue(renderer, emitter, arbiter, sources):
    playqueue = PlayQueueImpl(
        KalinkaConfig(),
        emitter,
        renderer.registry,
        renderer.pool,
        sources=sources,
        arbiter=arbiter,
    )
    await playqueue.__aenter__()
    yield playqueue
    await playqueue.__aexit__(None, None, None)


@pytest.fixture
def router():
    return FakeRouter()


@pytest.fixture
def device_bus():
    bus = EventBus[ExtDeviceState, ExtDeviceEventType, ExtDeviceEvent](  # type: ignore[type-var]
        initial_state=ExtDeviceState(power_on=False, volume=DeviceVolume())
    )
    yield bus
    bus.close()


@pytest.fixture
def capabilities(renderer):
    return OutputCapabilityTracker(renderer.registry)


@pytest.fixture
def direct(renderer, capabilities, arbiter, router, device_bus, queue):
    return DirectPlaybackService(
        "qobuz",
        config=KalinkaConfig(),
        registry=renderer.registry,
        capabilities=capabilities,
        pool=renderer.pool,
        arbiter=arbiter,
        device_router=lambda: router,
        device_events=device_bus,
    )


def _events(emitter) -> list:
    return [call.args[0] for call in emitter.dispatch.call_args_list]


def _states(emitter) -> list[PlaybackState]:
    return [e.state for e in _events(emitter) if isinstance(e, PlaybackStateChangedEvent)]


def _holders(emitter) -> list:
    return [
        e.control.plugin_id
        for e in _events(emitter)
        if isinstance(e, PlaybackControlChangedEvent)
    ]


def _enqueued(renderer) -> list[str]:
    return [
        c.enqueue_source.source.uri
        for c in renderer.commands
        if c.WhichOneof("op") == "enqueue_source"
    ]


async def _play_queue(queue, renderer, *tracks: str) -> None:
    await queue.add([example_track(t) for t in tracks])
    await queue.play()
    await asyncio.sleep(SETTLE_S)
    assert renderer.current is not None, "expected the queue to be playing"


async def _hold_and_play(direct, listener):
    hold = await direct.acquire("Qobuz Connect", listener)
    await hold.play(*_connect_track())
    await asyncio.sleep(SETTLE_S)
    return hold


async def test_a_plugin_takes_over_a_playing_queue(queue, renderer, direct, emitter):
    await _play_queue(queue, renderer, "1", "2")
    queue_session = renderer.session_id
    emitter.reset_mock()
    listener = Listener()

    hold = await _hold_and_play(direct, listener)

    events = _events(emitter)
    stopped = next(
        i
        for i, e in enumerate(events)
        if isinstance(e, PlaybackStateChangedEvent)
        and e.state.state is PlayerStateEnum.STOPPED
    )
    took = next(
        i for i, e in enumerate(events) if isinstance(e, PlaybackControlChangedEvent)
    )
    assert stopped < took, "the queue's stop is shown before the takeover"
    assert _holders(emitter) == ["qobuz"]
    assert renderer.session_id not in (None, queue_session)
    assert _enqueued(renderer)[-1] == CONNECT_URL
    shown = _states(emitter)[-1]
    assert shown.state is PlayerStateEnum.PLAYING
    assert shown.current_track.title == "Connect song"
    assert shown.index is None
    assert hold.renderer_id == SimRenderer.RENDERER_ID
    assert listener.states[-1].state is PlayerStateEnum.PLAYING


async def test_external_engine_releases_the_renderer_and_waits_before_queue_resumes(
    queue, renderer, arbiter, emitter
):
    from unittest.mock import AsyncMock

    await _play_queue(queue, renderer, "1", "2")
    listener = Mock(on_command=AsyncMock(), on_revoked=AsyncMock())
    service = ExternalPlaybackService("roon", arbiter, renderer.registry)
    hold = await service.acquire("Roon endpoint", listener)
    await asyncio.sleep(SETTLE_S)
    assert renderer.session_id is None
    assert len(queue.track_list) == 2
    _, track = _connect_track()
    hold.report(PlaybackState(state=PlayerStateEnum.PLAYING, current_track=track, position=24000))
    assert _states(emitter)[-1].position == 24000

    stopping, stopped = asyncio.Event(), asyncio.Event()

    async def stop(reason):
        stopping.set()
        await stopped.wait()

    listener.on_revoked.side_effect = stop
    resume = asyncio.create_task(queue.play())
    await asyncio.wait_for(stopping.wait(), 1)
    assert renderer.session_id is None
    assert arbiter.held_by_plugin
    stopped.set()
    await resume
    await asyncio.sleep(SETTLE_S)
    assert renderer.current is not None
    assert _states(emitter)[-1].index == 0
    listener.on_revoked.assert_awaited_once_with(RevokeReason.QUEUE_PLAY)


async def test_the_queue_keeps_its_place(queue, renderer, direct):
    await _play_queue(queue, renderer, "1", "2")
    await queue.next()
    await asyncio.sleep(SETTLE_S)

    await _hold_and_play(direct, Listener())

    assert len(queue.track_list) == 2
    assert queue.current_track_id == 1


async def test_the_mime_type_reaches_the_renderer(queue, renderer, direct):
    await _hold_and_play(direct, Listener())

    enqueue = [
        c for c in renderer.commands if c.WhichOneof("op") == "enqueue_source"
    ][-1]
    assert enqueue.enqueue_source.source.mime_type == "audio/flac"


@pytest.mark.parametrize("direct_mode", [False, True], ids=["queue", "direct"])
async def test_codec_display_metadata_does_not_change_renderer_routing(
    queue, renderer, direct, emitter, sources, direct_mode
):
    listener = Listener()
    hold = await direct.acquire("TIDAL", listener) if direct_mode else None
    # Switching to a legacy source must clear the previous stream's codec.
    for index, (source_format, codec) in enumerate(
        [
            ("application/dash+xml", "flac"),
            ("application/dash+xml", "aac"),
            ("audio/mp4", "flac"),
            ("audio/mp4", "aac"),
            ("audio/mp4", "alac"),
            ("audio/mp4", None),
            ("audio/flac", None),
            ("audio/mpeg", None),
        ]
    ):
        track = example_track(str(index))
        source = TrackSource(
            source=DirectUrl(url=f"https://cdn.example/{index}"),
            format=source_format,
            audio_codec=codec,
        )
        if hold is not None:
            await hold.play(source, track)
        else:

            async def retrieve(value=source):
                return value

            sources.serve(track.id, retrieve)
            await queue.replace([track])
            await queue.play()
        await asyncio.sleep(SETTLE_S)

        snapshot = await queue.get_playback_state()
        event = _states(emitter)[-1]
        for state in (snapshot, event):
            assert state.current_track == track
            assert state.mime_type == source_format
            assert state.audio_codec == codec
            assert state.model_dump()["audio_codec"] == codec
        if hold is not None:
            assert listener.states[-1].audio_codec == codec
        enqueue = [
            c for c in renderer.commands if c.WhichOneof("op") == "enqueue_source"
        ][-1]
        assert enqueue.enqueue_source.source.mime_type == source_format


@pytest.mark.parametrize("replacement", [False, True], ids=["clear", "replace"])
async def test_a_cleared_queue_does_not_report_the_previous_audio_codec(
    queue, renderer, emitter, sources, replacement
):
    track = example_track("1")

    async def retrieve():
        return TrackSource(
            source=DirectUrl(url="https://cdn.example/1"),
            format="audio/mp4",
            audio_codec="alac",
        )

    sources.serve(track.id, retrieve)
    await queue.replace([track])
    await queue.play()
    await asyncio.sleep(SETTLE_S)
    assert (await queue.get_playback_state()).audio_codec == "alac"

    if replacement:
        await queue.replace([example_track("2")])
    else:
        await queue.clear()
    await asyncio.sleep(SETTLE_S)

    for state in (await queue.get_playback_state(), _states(emitter)[-1]):
        assert state.audio_codec is None
        assert state.mime_type is None


async def test_playing_from_the_queue_takes_the_output_back(
    queue, renderer, direct, emitter, arbiter
):
    listener = Listener()
    await queue.add([example_track("1")])
    hold = await _hold_and_play(direct, listener)
    emitter.reset_mock()

    await queue.play()
    await asyncio.sleep(SETTLE_S)

    assert listener.revoked == [RevokeReason.QUEUE_PLAY]
    assert not hold.active
    assert not arbiter.held_by_plugin
    assert _holders(emitter) == [None]
    assert _enqueued(renderer)[-1] == "http://example/1.flac"
    assert renderer.current is not None
    assert _states(emitter)[-1].index == 0


async def test_a_revoked_hold_cannot_play(queue, renderer, direct):
    await queue.add([example_track("1")])
    hold = await _hold_and_play(direct, Listener())
    await queue.play()
    await asyncio.sleep(SETTLE_S)

    with pytest.raises(HoldEnded):
        await hold.play(*_connect_track("222"))
    assert _enqueued(renderer)[-1] == "http://example/1.flac"


async def test_transport_controls_reach_the_plugin_not_the_renderer(
    queue, renderer, direct, arbiter
):
    listener = Listener()
    await queue.add([example_track("1"), example_track("2")])
    await _hold_and_play(direct, listener)
    before = len(renderer.commands)

    await queue.pause(True)
    await queue.pause(False)
    assert await queue.seek(1234) == 1234
    await queue.next()
    await queue.prev()
    await asyncio.sleep(SETTLE_S)

    assert [c.kind for c in listener.commands] == [
        TransportKind.PAUSE,
        TransportKind.RESUME,
        TransportKind.SEEK,
        TransportKind.NEXT,
        TransportKind.PREV,
    ]
    assert listener.commands[2].position_ms == 1234
    assert len(renderer.commands) == before
    assert arbiter.control.seekable
    assert queue.current_track_id == 0


async def test_a_hold_that_cannot_seek_says_so_and_drops_seeks(
    queue, renderer, direct, arbiter
):
    listener = Listener()
    hold = await direct.acquire("AirPlay", listener, seekable=False)
    await hold.play(*_connect_track())
    await asyncio.sleep(SETTLE_S)
    assert not arbiter.control.seekable

    await queue.seek(1234)
    await queue.pause(True)
    await asyncio.sleep(SETTLE_S)

    assert [c.kind for c in listener.commands] == [TransportKind.PAUSE]


async def test_stop_gives_the_output_back_without_playing(
    queue, renderer, direct, arbiter
):
    listener = Listener()
    await queue.add([example_track("1")])
    await _hold_and_play(direct, listener)

    await queue.stop()
    await asyncio.sleep(SETTLE_S)

    assert listener.revoked == [RevokeReason.TAKEN_BACK]
    assert not arbiter.held_by_plugin
    assert renderer.current is None
    assert "http://example/1.flac" not in _enqueued(renderer)


async def test_clients_asking_for_the_state_get_the_plugins(queue, direct):
    await queue.add([example_track("1")])
    await _hold_and_play(direct, Listener())

    state = await queue.get_playback_state()

    assert state.current_track.title == "Connect song"
    assert state.index is None


async def test_queue_edits_do_not_cover_the_plugins_playback(
    queue, direct, emitter
):
    await _hold_and_play(direct, Listener())
    emitter.reset_mock()

    await queue.add([example_track("1")])
    await queue.clear()
    await asyncio.sleep(SETTLE_S)

    assert _states(emitter) == []


async def test_the_end_of_a_track_is_the_plugins_to_act_on(
    queue, renderer, direct, emitter
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    session = renderer.session_id
    emitter.reset_mock()

    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    await hold.play(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)

    assert listener.finished == 1
    assert all(s.state is not PlayerStateEnum.STOPPED for s in _states(emitter))
    assert renderer.session_id == session
    assert _enqueued(renderer)[-1] == "https://streaming.qobuz.test/222"
    assert hold.active


async def test_the_next_track_replaces_the_current_one(renderer, direct, queue):
    hold = await _hold_and_play(direct, Listener())

    await hold.play(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)

    assert renderer.current is not None
    assert renderer.queued == []
    assert _enqueued(renderer)[-1] == "https://streaming.qobuz.test/222"
    assert hold.state.current_track.id.id == "222"


async def test_releasing_returns_the_output_to_the_queue(
    queue, renderer, direct, emitter, arbiter
):
    listener = Listener()
    await queue.add([example_track("1")])
    hold = await _hold_and_play(direct, listener)
    emitter.reset_mock()

    await hold.release()
    await asyncio.sleep(SETTLE_S)

    assert listener.revoked == []
    assert not arbiter.held_by_plugin
    assert renderer.session_id is None
    assert _holders(emitter) == [None]
    shown = _states(emitter)[-1]
    assert shown.index == 0 and shown.current_track.title == "track1"


async def test_a_late_resolution_does_not_take_the_output_back(
    queue, renderer, direct, sources
):
    """The queue was fetching a track's URL when the plugin took over; the
    answer arriving afterwards must not start the queue again."""
    gate = asyncio.Event()
    track = example_track("1")

    async def held_back() -> TrackSource:
        await gate.wait()
        return await example_source(track.id)

    sources.serve(track.id, held_back)
    await queue.add([track])
    await queue.play()
    await asyncio.sleep(0.05)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)

    gate.set()
    await asyncio.sleep(SETTLE_S)

    assert hold.active
    assert listener.revoked == []
    assert "http://example/1.flac" not in _enqueued(renderer)


async def test_an_idle_hold_gives_the_output_back(
    queue, renderer, direct, arbiter, monkeypatch
):
    monkeypatch.setattr(renderer_player, "IDLE_RELEASE_TIMEOUT_S", 0.05)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)

    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)

    assert listener.revoked == [RevokeReason.IDLE]
    assert not hold.active
    assert not arbiter.held_by_plugin


async def test_a_lost_renderer_ends_the_hold(queue, renderer, direct, arbiter):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)

    renderer.pool.handle_renderer_removed(SimRenderer.RENDERER_ID)
    await asyncio.sleep(SETTLE_S)

    assert listener.revoked == [RevokeReason.OUTPUT_LOST]
    assert not hold.active
    assert not arbiter.held_by_plugin


async def test_a_renderer_that_restarts_mid_track_carries_on(
    queue, renderer, direct
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    renderer.report_position(30000)
    await asyncio.sleep(0.05)
    renderer.linked = False
    renderer.registry.disconnect(renderer.RENDERER_ID, renderer, clean=False)
    renderer.pool.suspend(renderer.RENDERER_ID, renderer)
    renderer.session_id = None
    renderer.current = None
    renderer.queued.clear()
    renderer.linked = True
    renderer.connect()

    await renderer.pool.reconcile(
        renderer_id=renderer.RENDERER_ID,
        reported_session_id="",
        reported_owner_server_id="test-server-id",
        ws_session=renderer,
    )
    await asyncio.sleep(0.3)

    assert hold.active
    assert listener.revoked == []
    assert renderer.current is not None
    offset = [
        c.enqueue_source.source.start_offset_ms
        for c in renderer.commands
        if c.WhichOneof("op") == "enqueue_source"
    ][-1]
    assert offset >= 30000


async def test_a_renderer_setting_that_stops_the_track_replays_it_on_the_session(
    queue, renderer, direct, arbiter, emitter, monkeypatch
):
    """A new output device drops every stream. The plugin's app must go on
    showing the track playing, and the hold must outlast the idle timeout."""
    monkeypatch.setattr(renderer_player, "IDLE_RELEASE_TIMEOUT_S", 0.1)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.set_next(*_connect_track("222"))
    renderer.report_position(30000)
    await asyncio.sleep(0.05)
    session = renderer.session_id
    told, shown = len(listener.states), len(_states(emitter))

    renderer.rebuild()
    await asyncio.sleep(0.4)

    assert hold.active
    assert listener.revoked == []
    assert arbiter.held_by_plugin
    assert renderer.session_id == session
    current, queued = [
        c.enqueue_source.source
        for c in renderer.commands
        if c.WhichOneof("op") == "enqueue_source"
    ][-2:]
    assert current.uri == CONNECT_URL and current.start_offset_ms >= 30000
    assert queued.uri == "https://streaming.qobuz.test/222"
    assert renderer.current == current.source_token
    assert renderer.queued == [queued.source_token]
    states = [s.state for s in listener.states[told:]]
    assert PlayerStateEnum.STOPPED not in states
    assert states[-1] is PlayerStateEnum.PLAYING
    assert all(s.state is not PlayerStateEnum.STOPPED for s in _states(emitter)[shown:])


async def test_each_play_of_a_hold_is_named_as_its_events_name_it(
    queue, renderer, direct, emitter
):
    PlaybackEventRelay(renderer.registry, renderer.pool, emitter.dispatch)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    plays = [(_states(emitter)[-1].play_id, renderer.current)]
    renderer.report_event(clipping(1200, renderer.current))

    renderer.rebuild()
    await asyncio.sleep(SETTLE_S)
    plays.append((_states(emitter)[-1].play_id, renderer.current))
    await hold.play(*_connect_track())
    await asyncio.sleep(SETTLE_S)
    plays.append((_states(emitter)[-1].play_id, renderer.current))
    await hold.set_next(*_connect_track())
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    plays.append((_states(emitter)[-1].play_id, renderer.current))
    renderer.report_event(clipping(3, renderer.current))

    named = [play_id for play_id, _ in plays]
    assert all(play_id == token_to_play_id(heard) for play_id, heard in plays)
    assert len(set(named)) == len(plays)
    assert listener.states[-1].play_id == named[-1]
    assert [
        (r.play_id, r.details)
        for r in _events(emitter)
        if isinstance(r, PlaybackEventReport)
    ] == [(named[0], {"clipped_samples": 1200}), (named[-1], {"clipped_samples": 3})]

    await hold.stop()
    await asyncio.sleep(SETTLE_S)
    assert _states(emitter)[-1].play_id is None


async def test_a_hold_never_names_a_play_as_the_queue_did(
    queue, renderer, direct, emitter
):
    await _play_queue(queue, renderer, "1")
    queued = (_states(emitter)[-1].play_id, renderer.current)

    await _hold_and_play(direct, Listener())

    held = (_states(emitter)[-1].play_id, renderer.current)
    assert held[0] == token_to_play_id(held[1])
    assert held[0] != queued[0]
    assert held[1] != queued[1]


async def test_without_a_renderer_nothing_is_taken(emitter, arbiter, device_bus):
    registry = RendererRegistry(offline_timeout_s=30.0)
    pool = SessionPool(registry, "test-server-id")
    playqueue = PlayQueueImpl(
        KalinkaConfig(),
        emitter,
        registry,
        pool,
        sources=FakeTrackSources(),
        arbiter=arbiter,
    )
    await playqueue.__aenter__()
    try:
        direct = DirectPlaybackService(
            "qobuz",
            config=KalinkaConfig(),
            registry=registry,
            capabilities=OutputCapabilityTracker(registry),
            pool=pool,
            arbiter=arbiter,
            device_router=lambda: FakeRouter(),
            device_events=device_bus,
        )
        with pytest.raises(OutputUnavailable):
            await direct.acquire("Qobuz Connect", Listener())
        assert not arbiter.held_by_plugin
        watcher = CapabilitiesListener()
        stop = direct.watch_output_capabilities(watcher)
        await asyncio.sleep(SETTLE_S)
        assert watcher.told == [OutputCapabilities()]
        stop()
    finally:
        await playqueue.__aexit__(None, None, None)


async def test_a_plugin_follows_what_the_renderer_plays_without_taking_it(
    renderer, direct, arbiter
):
    renderer.announce_capabilities(OutputCapabilities(dsd=True))
    watcher = CapabilitiesListener()

    stop = direct.watch_output_capabilities(watcher)
    renderer.announce_capabilities(OutputCapabilities(dsd=False))
    await asyncio.sleep(SETTLE_S)
    assert watcher.told == [OutputCapabilities(dsd=True), OutputCapabilities(dsd=False)]
    assert renderer.session_id is None
    assert not arbiter.held_by_plugin

    renderer.announce_capabilities(OutputCapabilities(dsd=True))
    stop()
    renderer.announce_capabilities(OutputCapabilities(dsd=False))
    await asyncio.sleep(SETTLE_S)
    assert watcher.told == [OutputCapabilities(dsd=True), OutputCapabilities(dsd=False)]


async def test_a_renderer_another_core_holds_refuses(
    queue, renderer, direct, arbiter
):
    renderer.accept = False

    with pytest.raises(OutputUnavailable):
        await direct.acquire("Qobuz Connect", Listener())

    assert not arbiter.held_by_plugin


async def test_a_second_acquire_ends_the_first_hold(queue, direct, arbiter):
    first_listener = Listener()
    first = await _hold_and_play(direct, first_listener)

    second = await direct.acquire("Qobuz Connect", Listener())

    assert not first.active
    assert first_listener.revoked == []
    assert second.active
    assert arbiter.owns(second)


async def test_volume_goes_through_the_device_in_charge(
    queue, renderer, direct, router, device_bus
):
    device = await RendererVolumeDevice(renderer.registry, renderer.pool, device_bus).start()
    router.device = device
    try:
        hold = await _hold_and_play(direct, Listener())

        await hold.set_volume(30)
        await asyncio.sleep(0.05)

        assert renderer.volume == 30
        assert (await hold.get_volume()).current_volume == 30
    finally:
        await device.shutdown()


class StepDevice:
    """A volume device counting in its own steps, as an amplifier does."""

    def __init__(self, max_volume: int):
        self.volume = DeviceVolume(max_volume=max_volume, current_volume=0)
        self.set_to: list[int] = []

    async def get_volume(self):
        return self.volume

    async def set_volume(self, volume):
        self.set_to.append(volume)


async def test_a_volume_percentage_is_of_the_devices_range(queue, direct, router):
    router.device = StepDevice(max_volume=160)
    hold = await _hold_and_play(direct, Listener())

    await hold.set_volume(50)

    assert router.device.set_to == [80]


async def test_the_plugin_hears_the_volume_and_every_change_to_it(
    queue, renderer, direct, router, device_bus
):
    device = await RendererVolumeDevice(renderer.registry, renderer.pool, device_bus).start()
    router.device = device
    listener = Listener()
    try:
        hold = await _hold_and_play(direct, listener)
        await asyncio.sleep(SETTLE_S)
        assert listener.volumes[-1].current_volume == 40

        await device.set_volume(55)
        await asyncio.sleep(SETTLE_S)
        assert listener.volumes[-1].current_volume == 55

        renderer.turn_knob(20)
        await asyncio.sleep(SETTLE_S)
        assert listener.volumes[-1].current_volume == 20

        await hold.release()
        heard = len(listener.volumes)
        device_bus.dispatch(
            VolumeChangedEvent.model_construct(
                event_type=ExtDeviceEventType.VolumeChanged,
                volume=DeviceVolume(max_volume=100, current_volume=70),
            )
        )
        await asyncio.sleep(SETTLE_S)
        assert len(listener.volumes) == heard
    finally:
        await device.shutdown()


async def test_the_speaker_test_displaces_the_plugin_and_says_so(
    queue, renderer, direct, arbiter
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    tones = TonePlayer(renderer.registry, renderer.pool, arbiter.vacate)

    await tones.play(SimRenderer.RENDERER_ID, "left", "http://10.0.0.5:8000/left.flac")
    await asyncio.sleep(0.05)

    assert listener.revoked == [RevokeReason.OTHER_HOLDER]
    assert not hold.active
    await tones.shutdown()


async def test_a_hold_is_not_saved_with_the_queue(tmp_path, monkeypatch):
    bus = EventBus[PlayQueueState, PlayQueueEventType, PlayQueueEvent](  # type: ignore[type-var]
        initial_state=PlayQueueState(
            playback_state=PlaybackState(),
            track_list=[],
            playback_mode=PlaybackMode(
                shuffle=False, repeat_single=False, repeat_all=False
            ),
        )
    )
    bus.dispatch(
        PlaybackControlChangedEvent(
            control=PlaybackControl.exclusive("qobuz", "Qobuz Connect")
        )
    )
    assert bus.get_snapshot().playback_control.is_exclusive
    path = tmp_path / "state.json"
    monkeypatch.setattr(state_keeper, "STATE_FILE", str(path))

    await state_keeper.save_state(bus)
    bus.close()

    assert "playback_control" not in json.loads(path.read_text())


async def _replayed_control(bus) -> PlaybackControl:
    async with bus.stream(list(PlayQueueEventType)) as events:
        replay = await asyncio.wait_for(anext(events), 2)
    return replay.state.playback_control


async def test_a_client_joining_mid_hold_is_told_the_queue_is_not_playing(
    renderer, device_bus
):
    bus = EventBus[PlayQueueState, PlayQueueEventType, PlayQueueEvent](  # type: ignore[type-var]
        initial_state=PlayQueueState(
            playback_state=PlaybackState(),
            track_list=[],
            playback_mode=PlaybackMode(
                shuffle=False, repeat_single=False, repeat_all=False
            ),
        )
    )
    arbiter = PlaybackArbiter(bus)
    queue = PlayQueueImpl(
        KalinkaConfig(),
        bus,
        renderer.registry,
        renderer.pool,
        sources=FakeTrackSources(),
        arbiter=arbiter,
    )
    await queue.__aenter__()
    direct = DirectPlaybackService(
        "qobuz",
        config=KalinkaConfig(),
        registry=renderer.registry,
        capabilities=OutputCapabilityTracker(renderer.registry),
        pool=renderer.pool,
        arbiter=arbiter,
        device_router=lambda: FakeRouter(),
        device_events=device_bus,
    )
    try:
        assert not (await _replayed_control(bus)).is_exclusive

        hold = await _hold_and_play(direct, Listener())
        assert await _replayed_control(bus) == PlaybackControl.exclusive(
            "qobuz", "Qobuz Connect"
        )

        await hold.release()
        assert not (await _replayed_control(bus)).is_exclusive
    finally:
        await queue.__aexit__(None, None, None)
        bus.close()


def _second_renderer(renderer: SimRenderer) -> SimRenderer:
    other = SimRenderer(renderer.registry, renderer.pool, renderer_id="rid-b")
    other.connect()
    return other


@pytest.fixture
def live_audio(direct, renderer):
    registry = LiveAudioRegistry()
    direct._live_audio = registry
    renderer.announce_capabilities(OutputCapabilities(live_pcm=1))
    yield registry
    registry.close()


async def test_live_capture_and_hold_survive_identical_capability_renderer_moves(
    queue, renderer, direct, live_audio
):
    other = _second_renderer(renderer)
    other.announce_capabilities(OutputCapabilities(live_pcm=1))
    other.server_addr = ("192.0.2.20", 8000)
    other.registry.get(other.RENDERER_ID).server_addr = other.server_addr
    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    listener = Listener()
    hold = await direct.acquire("Bluetooth", listener, seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    first = list(live_audio.routes.values())[0]
    first.activate()
    source.offer(bytes(480 * 4))
    await queue.switch_renderer("rid-b")
    await asyncio.sleep(SETTLE_S)
    assert hold.active and hold.renderer_id == "rid-b"
    assert not source.closed and source.frames == 480 and source.epoch == 1
    assert first.closed and len(live_audio.routes) == 1
    assert "192.0.2.20:8000/live-audio/" in _enqueued(other)[-1]
    assert listener.revoked == []
    await queue.switch_renderer(renderer.RENDERER_ID)
    await asyncio.sleep(SETTLE_S)
    assert hold.active and hold.renderer_id == renderer.RENDERER_ID
    assert source.epoch == 1
    await hold.release()
    assert not live_audio.routes


async def test_live_route_preflight_keeps_output_when_target_needs_upgrade(
    queue, renderer, direct, live_audio
):
    _second_renderer(renderer)
    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    hold = await direct.acquire("Bluetooth", Listener(), seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    with pytest.raises(OutputUnavailable, match="upgrade"):
        await queue.switch_renderer("rid-b")
    assert hold.active and hold.renderer_id == renderer.RENDERER_ID
    assert len(live_audio.routes) == 1
    await hold.release()


async def test_live_reset_pause_and_resume_retire_old_routes(direct, live_audio):
    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    hold = await direct.acquire("Bluetooth", Listener(), seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    first = next(iter(live_audio.routes.values()))
    source.reset(PcmFormat(44100, 2, "S24_3LE"))
    await asyncio.sleep(SETTLE_S)
    assert first.closed and len(live_audio.routes) == 1
    assert next(iter(live_audio.routes.values())).format.sample_rate == 44100
    await hold.pause()
    await asyncio.sleep(SETTLE_S)
    assert not live_audio.routes
    source.offer(bytes(441 * 6))
    await hold.resume()
    await asyncio.sleep(SETTLE_S)
    fresh = next(iter(live_audio.routes.values()))
    fresh.activate()
    assert fresh.cursor == 441
    await hold.release()


async def test_live_takeover_cancels_pending_recovery(queue, direct, live_audio):
    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    listener = Listener()
    hold = await direct.acquire("Bluetooth", listener, seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    source.reset()
    await queue.add([example_track("1")])
    await queue.play(0)
    await asyncio.sleep(SETTLE_S)
    assert not hold.active and not live_audio.routes
    assert listener.revoked == [RevokeReason.QUEUE_PLAY]


async def test_the_plugins_playback_moves_with_the_renderer(
    queue, renderer, direct, emitter
):
    other = _second_renderer(renderer)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    renderer.report_position(30000)
    await asyncio.sleep(0.05)
    emitter.reset_mock()
    listener.states.clear()

    await queue.switch_renderer("rid-b")
    await asyncio.sleep(SETTLE_S)

    moved = [
        c.enqueue_source.source
        for c in other.commands
        if c.WhichOneof("op") == "enqueue_source"
    ]
    assert [m.uri for m in moved] == [CONNECT_URL]
    assert moved[0].start_offset_ms >= 30000
    assert renderer.session_id is None
    assert other.current is not None
    assert hold.active and hold.renderer_id == "rid-b"
    assert listener.revoked == []
    assert renderer.registry.active_id() == "rid-b"
    assert renderer.registry.selected_id == "rid-b"
    shown = [s.state for s in _states(emitter)] + [s.state for s in listener.states]
    assert PlayerStateEnum.STOPPED not in shown
    assert _states(emitter)[-1].current_track.title == "Connect song"


async def test_a_paused_track_moves_paused(queue, renderer, direct, emitter):
    other = _second_renderer(renderer)
    hold = await _hold_and_play(direct, Listener())
    await hold.pause()
    await asyncio.sleep(0.05)

    await queue.switch_renderer("rid-b")
    await asyncio.sleep(SETTLE_S)

    ops = [c.WhichOneof("op") for c in other.commands]
    assert ops.index("enqueue_source") < ops.index("pause")
    assert _states(emitter)[-1].state is PlayerStateEnum.PAUSED


async def test_a_busy_target_leaves_the_playback_where_it_was(
    queue, renderer, direct
):
    other = _second_renderer(renderer)
    other.accept = False
    hold = await _hold_and_play(direct, Listener())
    playing = renderer.current

    with pytest.raises(RendererBusy):
        await queue.switch_renderer("rid-b")

    assert hold.active and hold.renderer_id == SimRenderer.RENDERER_ID
    assert renderer.current == playing
    assert renderer.registry.selected_id is None


async def test_moving_to_where_it_plays_only_pins_the_choice(
    queue, renderer, direct
):
    hold = await _hold_and_play(direct, Listener())
    before = len(renderer.commands)

    await queue.switch_renderer(SimRenderer.RENDERER_ID)

    assert len(renderer.commands) == before
    assert renderer.registry.selected_id == SimRenderer.RENDERER_ID
    assert hold.renderer_id == SimRenderer.RENDERER_ID


@pytest.mark.parametrize("settled_stop", [False, True])
async def test_switching_renderer_releases_a_stopped_hold(
    queue, renderer, direct, arbiter, settled_stop
):
    other = _second_renderer(renderer)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.stop()
    if settled_stop:
        await asyncio.sleep(0.05)

    await queue.switch_renderer("rid-b")
    await asyncio.sleep(0.05)

    assert not hold.active and not arbiter.control.is_exclusive
    assert listener.revoked == [RevokeReason.IDLE]
    assert renderer.session_id is None and other.session_id is None
    assert renderer.registry.selected_id == "rid-b"
    assert _enqueued(other) == []


async def test_stopping_while_renderer_switches_releases_the_new_session(
    queue, renderer, direct, arbiter, monkeypatch
):
    other = _second_renderer(renderer)
    hold = await _hold_and_play(direct, Listener())
    opening, proceed = asyncio.Event(), asyncio.Event()
    open_session = other.send_session_open

    async def delayed_open(*args, **kwargs):
        await open_session(*args, **kwargs)
        opening.set()
        await proceed.wait()

    monkeypatch.setattr(other, "send_session_open", delayed_open)
    move = asyncio.create_task(queue.switch_renderer("rid-b"))
    try:
        await asyncio.wait_for(opening.wait(), 1)
        await hold.stop()
    finally:
        proceed.set()
        await asyncio.wait_for(move, 1)

    assert not hold.active and not arbiter.control.is_exclusive
    assert renderer.session_id is None and other.session_id is None
    assert _enqueued(other) == []


async def test_the_queue_plays_where_the_plugin_was_moved(
    queue, renderer, direct
):
    other = _second_renderer(renderer)
    await queue.add([example_track("1")])
    await _hold_and_play(direct, Listener())
    await queue.switch_renderer("rid-b")
    await asyncio.sleep(SETTLE_S)

    await queue.play()
    await asyncio.sleep(SETTLE_S)

    assert _enqueued(other)[-1] == "http://example/1.flac"


async def test_sequential_source_reports_timeline_offset(queue, renderer, direct):
    listener = Listener()
    hold = await direct.acquire('Spotify Connect', listener)
    source, track = _connect_track()
    source = source.model_copy(update={'sequential': True, 'timeline_offset_ms': 45000})
    await hold.play(source, track)
    await asyncio.sleep(SETTLE_S)
    renderer.report_position(1000)
    await asyncio.sleep(.05)
    assert listener.states[-1].position >= 46000
    enqueue = [c for c in renderer.commands if c.WhichOneof('op') == 'enqueue_source'][-1]
    assert enqueue.enqueue_source.source.start_offset_ms == 0


def _sequential_track(title: str) -> Track:
    entity = EntityId(id=title, type=EntityType.TRACK, source="airplay")
    return Track(
        id=entity, title=title, duration=200, album=Album(id=entity, title=title)
    )


async def _play_sequential(direct, listener):
    hold = await direct.acquire("AirPlay", listener)
    source, track = _connect_track()
    await hold.play(source.model_copy(update={"sequential": True}), track)
    await asyncio.sleep(SETTLE_S)
    return hold


async def test_show_changes_the_track_without_touching_what_plays(
    queue, renderer, direct, emitter
):
    listener = Listener()
    hold = await _play_sequential(direct, listener)
    renderer.report_position(50000)
    await asyncio.sleep(0.05)
    commands = len(renderer.commands)

    await hold.show(_sequential_track("Second"), 0)
    await asyncio.sleep(0.05)

    assert len(renderer.commands) == commands
    for state in (listener.states[-1], _states(emitter)[-1]):
        assert state.current_track.title == "Second"
        assert 0 <= state.position < 1000
    renderer.report_position(150000)
    await asyncio.sleep(0.05)
    assert listener.states[-1].current_track.title == "Second"
    # Shown at 0 once the renderer had played on somewhat past 50000.
    assert 90000 < listener.states[-1].position <= 100000


async def test_a_track_shown_while_paused_keeps_its_position(queue, renderer, direct):
    listener = Listener()
    hold = await _play_sequential(direct, listener)
    renderer.position_ms = 20000
    await hold.pause()
    await asyncio.sleep(SETTLE_S)

    await hold.show(_sequential_track("Second"), 7000)
    await asyncio.sleep(0.05)

    assert listener.states[-1].state == PlayerStateEnum.PAUSED
    assert listener.states[-1].position == 7000


async def test_playing_again_drops_what_show_set(queue, renderer, direct):
    listener = Listener()
    hold = await _play_sequential(direct, listener)
    await hold.show(_sequential_track("Second"), 600000)

    source, track = _connect_track("222")
    await hold.play(source.model_copy(update={"sequential": True}), track)
    await asyncio.sleep(SETTLE_S)

    assert listener.states[-1].current_track == track
    assert listener.states[-1].position < 600000


async def test_a_seekable_source_keeps_its_own_timeline(queue, renderer, direct):
    hold = await _hold_and_play(direct, Listener())
    with pytest.raises(ValueError):
        await hold.show(_sequential_track("Shown"), 600000)
    assert hold.state.current_track.title == "Connect song"


async def test_show_needs_something_playing_and_a_live_hold(queue, renderer, direct):
    hold = await direct.acquire("AirPlay", Listener())
    with pytest.raises(ValueError):
        await hold.show(_sequential_track("Second"), 0)
    await hold.release()
    with pytest.raises(HoldEnded):
        await hold.show(_sequential_track("Second"), 0)


async def test_show_is_refused_once_the_stream_has_finished(queue, renderer, direct):
    listener = Listener()
    hold = await _play_sequential(direct, listener)
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert listener.finished == 1
    states = len(listener.states)

    with pytest.raises(ValueError):
        await hold.show(_sequential_track("Second"), 0)
    assert len(listener.states) == states


async def test_a_sequential_source_is_revoked_when_the_renderer_restarts(
    queue, renderer, direct
):
    """It cannot be opened again, and the session it played on is gone."""
    listener = Listener()
    hold = await _play_sequential(direct, listener)
    before = len(_enqueued(renderer))

    await renderer.restart()
    await asyncio.sleep(SETTLE_S)

    assert not hold.active
    assert listener.revoked == [RevokeReason.OUTPUT_LOST]
    assert len(_enqueued(renderer)) == before


async def test_a_setting_that_stops_a_sequential_source_leaves_a_new_one_to_the_plugin(
    queue, renderer, direct
):
    """It cannot be opened again, but the session is still there: the plugin
    is shown the stop, and the hold waits for the stream it makes next."""
    listener = Listener()
    hold = await _play_sequential(direct, listener)
    session = renderer.session_id
    before, told = len(_enqueued(renderer)), len(listener.states)

    renderer.rebuild()
    await asyncio.sleep(SETTLE_S)

    assert hold.active
    assert listener.revoked == []
    assert len(_enqueued(renderer)) == before, "nothing is opened again"
    assert [s.state for s in listener.states[told:]] == [PlayerStateEnum.STOPPED]

    source, track = _connect_track("222")
    await hold.play(source.model_copy(update={"sequential": True}), track)
    await asyncio.sleep(SETTLE_S)

    assert renderer.session_id == session
    assert _enqueued(renderer)[-1] == "https://streaming.qobuz.test/222"
    assert listener.states[-1].state is PlayerStateEnum.PLAYING


async def test_a_sequential_source_a_setting_stopped_idles_out_as_any_stop_does(
    queue, renderer, direct, monkeypatch
):
    monkeypatch.setattr(renderer_player, "IDLE_RELEASE_TIMEOUT_S", 0.1)
    listener = Listener()
    hold = await _play_sequential(direct, listener)
    told = len(listener.states)

    renderer.rebuild()
    await asyncio.sleep(0.4)

    assert not hold.active
    assert listener.revoked == [RevokeReason.IDLE]
    assert [s.state for s in listener.states[told:]] == [PlayerStateEnum.STOPPED]


async def test_sequential_source_target_change_revokes(queue, renderer, direct):
    listener = Listener()
    hold = await direct.acquire('Spotify Connect', listener)
    source, track = _connect_track()
    source = source.model_copy(update={'sequential': True})
    await hold.play(source, track)
    await asyncio.sleep(SETTLE_S)
    commit = Mock()
    await hold.move_to('different-renderer', commit)
    await asyncio.sleep(.05)
    assert not hold.active
    assert listener.revoked == [RevokeReason.OUTPUT_LOST]
    commit.assert_called_once()


async def test_sequential_feedback_uses_control_points_without_polling(
    queue, renderer, direct, emitter
):
    listener = Listener()
    hold = await direct.acquire('Spotify Connect', listener)
    source, track = _connect_track()
    source = source.model_copy(update={'sequential': True})
    await hold.play(source, track)
    await asyncio.sleep(SETTLE_S)
    anchor = listener.states[-1]
    assert anchor.state == PlayerStateEnum.PLAYING
    assert anchor.timestamp_ns > 0
    states = len(listener.states)
    events = len(_events(emitter))
    polled = _snapshot_requests(renderer)
    await asyncio.sleep(1.1)
    assert len(listener.states) == states
    assert len(_events(emitter)) == events
    assert _snapshot_requests(renderer) == polled
    assert (time.monotonic_ns() - anchor.timestamp_ns) // 1_000_000 >= 1000

    # Real transitions still provide new anchors and reach public subscribers.
    renderer.position_ms = 10000
    await hold.pause()
    await asyncio.sleep(SETTLE_S)
    assert listener.states[-1].state == PlayerStateEnum.PAUSED
    assert listener.states[-1].position == 10000
    assert _states(emitter)[-1].state == PlayerStateEnum.PAUSED
    assert _states(emitter)[-1].position == 10000
    await hold.resume()
    await asyncio.sleep(SETTLE_S)
    assert listener.states[-1].state == PlayerStateEnum.PLAYING
    assert listener.states[-1].position >= 10000
    assert _states(emitter)[-1].state == PlayerStateEnum.PLAYING
    assert _states(emitter)[-1].position >= 10000
    assert _snapshot_requests(renderer) == polled


def _snapshot_requests(renderer) -> int:
    return sum(c.WhichOneof('op') == 'request_snapshot' for c in renderer.commands)


async def test_sequential_source_refuses_an_offset_or_a_seek(queue, renderer, direct):
    hold = await direct.acquire('Spotify Connect', Listener())
    source, track = _connect_track()
    source = source.model_copy(update={'sequential': True})
    with pytest.raises(ValueError):
        await hold.play(source, track, start_offset_ms=1000)
    await hold.play(source, track)
    await asyncio.sleep(SETTLE_S)
    with pytest.raises(ValueError):
        await hold.seek(30000)
    await asyncio.sleep(SETTLE_S)
    assert not any(c.WhichOneof('op') == 'seek' for c in renderer.commands)


async def test_a_finished_sequential_source_is_finished_once(queue, renderer, direct):
    listener = Listener()
    hold = await direct.acquire('Spotify Connect', listener)
    source, track = _connect_track()
    await hold.play(source.model_copy(update={'sequential': True}), track)
    await asyncio.sleep(SETTLE_S)
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    polled = _snapshot_requests(renderer)
    await asyncio.sleep(2.2)
    assert listener.finished == 1
    assert _snapshot_requests(renderer) == polled


async def test_a_paused_sequential_source_is_not_polled(queue, renderer, direct):
    hold = await direct.acquire('Spotify Connect', Listener())
    source, track = _connect_track()
    await hold.play(source.model_copy(update={'sequential': True}), track)
    await asyncio.sleep(SETTLE_S)
    await hold.pause()
    await asyncio.sleep(SETTLE_S)
    polled = _snapshot_requests(renderer)
    await asyncio.sleep(1.2)
    assert _snapshot_requests(renderer) == polled


async def test_a_seekable_source_is_not_polled(queue, renderer, direct):
    hold = await direct.acquire('Spotify Connect', Listener())
    await hold.play(*_connect_track())
    await asyncio.sleep(1.2)
    assert _snapshot_requests(renderer) == 0


async def test_stop_retains_session_and_immediate_play_ignores_old_finish(
    queue, renderer, direct
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    session = renderer.session_id
    await hold.stop()
    assert hold.state.state == PlayerStateEnum.STOPPED
    await hold.play(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)
    assert renderer.session_id == session
    assert hold.active and hold.state.state == PlayerStateEnum.PLAYING
    assert hold.state.current_track.id.id == "222"
    assert listener.finished == 0


async def test_stopped_hold_expires_and_cannot_be_reused(
    queue, renderer, direct, monkeypatch
):
    monkeypatch.setattr(renderer_player, "IDLE_RELEASE_TIMEOUT_S", 0.05)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.stop()
    await asyncio.sleep(SETTLE_S)
    assert listener.revoked == [RevokeReason.IDLE]
    assert listener.finished == 0
    assert not hold.active and renderer.session_id is None
    with pytest.raises(HoldEnded):
        await hold.stop()
    with pytest.raises(HoldEnded):
        await hold.set_next(*_connect_track("222"))


async def test_next_source_is_queued_immediately_and_promotes_metadata_without_replay(
    queue, renderer, direct
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    session = renderer.session_id
    source, track = _connect_track("222")
    await hold.set_next(source, track)
    await asyncio.sleep(SETTLE_S)
    assert len(renderer.queued) == 1
    assert renderer.position_ms == 0
    assert hold.state.current_track.id.id == "111"
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track == track
    assert hold.state.state == PlayerStateEnum.PLAYING
    assert listener.started_next == [track]
    assert listener.finished == 0
    assert renderer.session_id == session
    assert len(_enqueued(renderer)) == 2
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert listener.finished == 1


@pytest.mark.parametrize("delivered", [False, True])
async def test_next_source_can_be_replaced_and_cleared(
    queue, renderer, direct, delivered
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.set_next(*_connect_track("222"))
    if delivered:
        await asyncio.sleep(SETTLE_S)
    await hold.set_next(*_connect_track("333"))
    await asyncio.sleep(SETTLE_S)
    assert len(renderer.queued) == 1
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track.id.id == "333"
    assert [track.id.id for track in listener.started_next] == ["333"]
    await hold.set_next(*_connect_track("444"))
    await hold.set_next(None)
    await asyncio.sleep(SETTLE_S)
    assert renderer.queued == []
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert listener.finished == 1


@pytest.mark.parametrize("action", ["stop", "play"])
@pytest.mark.parametrize("delivered", [False, True])
async def test_stopping_or_replacing_current_clears_queued_source(
    queue, renderer, direct, action, delivered
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.set_next(*_connect_track("222"))
    if delivered:
        await asyncio.sleep(SETTLE_S)
        assert len(renderer.queued) == 1
    if action == "stop":
        await hold.stop()
    else:
        await hold.play(*_connect_track("333"))
    await asyncio.sleep(SETTLE_S)
    assert renderer.queued == []
    assert listener.started_next == []
    assert listener.finished == 0
    if action == "stop":
        assert renderer.current is None
        assert hold.state.state == PlayerStateEnum.STOPPED
    else:
        assert hold.state.current_track.id.id == "333"


@pytest.mark.parametrize("delivered", [False, True])
async def test_fixed_output_gives_up_the_queued_source(
    queue, renderer, direct, monkeypatch, delivered
):
    """Full level: nothing may play until someone presses play."""
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    opened, deliver = asyncio.Event(), hold._player._routes.deliver

    async def slowly(*args):
        await opened.wait()
        return await deliver(*args)

    monkeypatch.setattr(hold._player._routes, "deliver", slowly)
    if delivered:
        opened.set()
    await hold.set_next(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)

    renderer.rebuild(resumable=False)
    await asyncio.sleep(SETTLE_S)
    opened.set()
    await asyncio.sleep(SETTLE_S)

    assert renderer.current is None
    assert hold.state.state == PlayerStateEnum.STOPPED
    assert listener.started_next == [] and listener.finished == 0


async def test_a_setting_that_drops_the_last_track_keeps_what_was_asked_for_since(
    queue, renderer, direct, monkeypatch
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.pause()
    await asyncio.sleep(SETTLE_S)
    opened, deliver = asyncio.Event(), hold._player._routes.deliver

    async def slowly(*args):
        await opened.wait()
        return await deliver(*args)

    monkeypatch.setattr(hold._player._routes, "deliver", slowly)
    await hold.play(*_connect_track("222"))
    await hold.set_next(*_connect_track("333"))
    await asyncio.sleep(SETTLE_S)

    renderer.rebuild()
    await asyncio.sleep(SETTLE_S)
    opened.set()
    await asyncio.sleep(SETTLE_S)
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)

    assert [track.id.id for track in listener.started_next] == ["333"]


async def test_invalid_next_does_not_displace_valid_queued_source(
    queue, renderer, direct
):
    listener = Listener()
    hold = await direct.acquire("Qobuz Connect", listener)
    source, track = _connect_track("222")
    with pytest.raises(ValueError):
        await hold.set_next(source, track)
    await hold.play(*_connect_track())
    await hold.set_next(source, track)
    with pytest.raises(ValueError):
        await hold.set_next(source)
    with pytest.raises(ValueError):
        await hold.set_next(source.model_copy(update={"sequential": True}), track)
    await asyncio.sleep(SETTLE_S)
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track == track


async def test_queued_source_moves_with_current_to_another_renderer(
    queue, renderer, direct
):
    other = _second_renderer(renderer)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.set_next(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)
    await queue.switch_renderer("rid-b")
    await asyncio.sleep(SETTLE_S)
    assert len(other.queued) == 1
    other.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track.id.id == "222"
    assert len(listener.started_next) == 1
    assert renderer.session_id is None


async def test_queued_source_is_restored_after_renderer_reconnect(
    queue, renderer, direct
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.set_next(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)
    renderer.report_position(30000)
    await asyncio.sleep(0.05)
    renderer.linked = False
    renderer.registry.disconnect(renderer.RENDERER_ID, renderer, clean=False)
    renderer.pool.suspend(renderer.RENDERER_ID, renderer)
    renderer.session_id = None
    renderer.current = None
    renderer.queued.clear()
    renderer.linked = True
    renderer.connect()
    await renderer.pool.reconcile(
        renderer_id=renderer.RENDERER_ID,
        reported_session_id="",
        reported_owner_server_id="test-server-id",
        ws_session=renderer,
    )
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track.id.id == "111"
    assert len(renderer.queued) == 1
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track.id.id == "222"
    assert len(listener.started_next) == 1
    assert hold.active and listener.revoked == []


async def test_next_is_queued_while_paused_without_starting_it(queue, renderer, direct):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.pause()
    await asyncio.sleep(SETTLE_S)
    await hold.set_next(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)
    assert len(renderer.queued) == 1
    assert hold.state.state == PlayerStateEnum.PAUSED
    assert hold.state.current_track.id.id == "111"
    assert listener.started_next == []
    await hold.resume()
    await asyncio.sleep(SETTLE_S)
    assert len(renderer.queued) == 1
    assert len(_enqueued(renderer)) == 2
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track.id.id == "222"
    assert len(listener.started_next) == 1


@pytest.mark.parametrize("position_ms", [1000, DURATION_MS - 5000])
async def test_seeking_keeps_next_queued_without_fetching_it_again(
    queue, renderer, direct, position_ms
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.set_next(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)
    queued = list(renderer.queued)
    await hold.seek(position_ms)
    await asyncio.sleep(SETTLE_S)
    assert len(queued) == 1 and renderer.queued == queued
    assert len(_enqueued(renderer)) == 2
    assert listener.started_next == []
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track.id.id == "222"
    assert len(listener.started_next) == 1


async def test_unknown_duration_does_not_delay_next(
    queue, renderer, direct, monkeypatch
):
    monkeypatch.setattr("tests.sim_renderer.DURATION_MS", 0)
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.set_next(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)
    assert len(renderer.queued) == 1
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.current_track.id.id == "222"
    assert listener.finished == 0


@pytest.mark.parametrize("action", ["clear", "release", "take_back"])
async def test_cancelled_next_cannot_start_later(queue, renderer, direct, action):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    await hold.set_next(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)
    assert len(renderer.queued) == 1
    if action == "clear":
        await hold.set_next(None)
    elif action == "release":
        await hold.release()
    else:
        await queue.stop()
    await asyncio.sleep(SETTLE_S)
    assert renderer.queued == []
    renderer.finish_current()
    await asyncio.sleep(SETTLE_S)
    assert renderer.current is None
    assert listener.started_next == []


async def test_a_manual_upgrade_hands_the_plugin_back_normally(
    queue, renderer, direct, arbiter
):
    from kalinka_server.renderer_proto import renderer_pb2 as pb
    from kalinka_server.renderer_upgrade import RendererUpgradeService

    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    renderer.registry.get(renderer.RENDERER_ID).upgrade_supported = True
    service = RendererUpgradeService(
        renderer.registry,
        lambda rid: renderer.pool.get(rid) is not None,
        arbiter.vacate,
    )
    renderer.pool.set_upgrade_guard(service.is_upgrading)

    async def send_upgrade(message_id, target):
        assert renderer.session_id is None
        service.handle_reply(
            renderer.RENDERER_ID, renderer, message_id,
            pb.UpgradeResult(accepted=True, detail="upgrading"),
        )

    renderer.send_upgrade = send_upgrade
    await service.upgrade(renderer.RENDERER_ID, "99.0.0", interrupt=True)
    await asyncio.sleep(0.05)
    assert listener.revoked == [RevokeReason.OTHER_HOLDER]
    assert not hold.active
    assert renderer.pool.get(renderer.RENDERER_ID) is None


async def test_live_http_recovery_keeps_input_and_does_not_publish_fatal_error(
    renderer, direct, live_audio
):
    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    listener = Listener()
    hold = await direct.acquire("Bluetooth", listener, seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    first = next(iter(live_audio.routes.values()))
    renderer.fail_current()
    await asyncio.sleep(0.7)
    assert hold.active and listener.revoked == []
    assert first.closed and not source.closed
    assert len(live_audio.routes) == 1
    assert not any(state.state == PlayerStateEnum.ERROR for state in listener.states)
    await hold.pause()
    await asyncio.sleep(SETTLE_S)
    assert hold.state.state == PlayerStateEnum.PAUSED
    assert hold._player._release_task is None
    await hold.release()


async def test_live_ready_and_source_frame_feedback_are_bound_to_current_stream(
    renderer, direct, live_audio
):
    from kalinka_server.renderer_proto import renderer_pb2 as pb
    from kalinka_server.renderer_state import StateChange

    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    hold = await direct.acquire("Bluetooth", Listener(), seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    route = next(iter(live_audio.routes.values()))
    reader = await route.open(0, None)
    await reader.read(32)
    source.offer(bytes(480 * 4))
    ready = pb.PlaybackStateChanged(
        state=pb.PLAYBACK_STATE_PREPARING,
        source_token="999999",
        live_ready=True,
    )
    renderer._send(StateChange.PLAYBACK, ready)
    assert not route.ready
    ready.source_token = renderer.current
    renderer._send(StateChange.PLAYBACK, ready)
    assert route.ready and route.cursor == 480
    source.offer(bytes(480 * 4))
    await reader.read(4096)
    # Nominal playback time is misleading after clock correction; actual
    # source-frame feedback must win and force a fresh route at excessive lag.
    source.offer(bytes(48000 * 4))
    renderer._send(
        StateChange.PLAYBACK,
        pb.PlaybackStateChanged(
            state=pb.PLAYBACK_STATE_PLAYING,
            source_token=renderer.current,
            position_ms=1000,
            position_valid=True,
            live_source_frame=480,
        ),
    )
    await asyncio.sleep(0.4)
    assert route.closed and hold.active
    assert len(live_audio.routes) == 1
    assert next(iter(live_audio.routes.values())).id != route.id
    await reader.aclose()
    await hold.release()


@pytest.mark.parametrize("mode", ["gated", "ready", "paused"])
async def test_live_readiness_recovers_after_reconnecting_the_same_session(
    renderer, direct, live_audio, monkeypatch, mode
):
    from kalinka_server.live_audio import RECORD
    from kalinka_server.renderer_proto import renderer_pb2 as pb
    from kalinka_server.renderer_state import StateChange

    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    listener = Listener()
    hold = await direct.acquire("Bluetooth", listener, seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    route = next(iter(live_audio.routes.values()))
    reader = await route.open(0, None)
    await reader.read(32)
    source.offer(bytes(480 * 4))
    ready = pb.PlaybackStateChanged(
        state=pb.PLAYBACK_STATE_PREPARING,
        source_token=renderer.current,
        live_ready=True,
    )
    original_snapshot = renderer._snapshot

    def snapshot():
        result = original_snapshot()
        if renderer.current is not None:
            result.current_source.source_token = renderer.current
            result.playback_state = (
                pb.PLAYBACK_STATE_PREPARING
                if mode == "gated"
                else pb.PLAYBACK_STATE_PLAYING
            )
        return result

    monkeypatch.setattr(renderer, "_snapshot", snapshot)
    try:
        if mode != "gated":
            renderer._send(StateChange.PLAYBACK, ready)
        if mode == "paused":
            await hold.pause()
            await asyncio.sleep(SETTLE_S)
        session_id = renderer.session_id
        renderer.linked = False
        renderer.registry.disconnect(renderer.RENDERER_ID, renderer, clean=False)
        renderer.pool.suspend(renderer.RENDERER_ID, renderer)
        # ALSA becomes ready while the control link is down; the event is lost.
        renderer._send(StateChange.PLAYBACK, ready)
        source.offer(bytes(480 * 4))
        renderer.linked = True
        renderer.connect()
        await renderer.pool.reconcile(
            renderer_id=renderer.RENDERER_ID,
            reported_session_id=session_id,
            reported_owner_server_id="test-server-id",
            ws_session=renderer,
        )
        await asyncio.sleep(0.5)
        assert renderer.session_id == session_id
        assert hold.active and not source.closed and listener.revoked == []
        assert not any(s.state == PlayerStateEnum.ERROR for s in listener.states)
        if mode == "paused":
            assert live_audio.routes == {}
            assert hold.state.state == PlayerStateEnum.PAUSED
            return
        current = next(iter(live_audio.routes.values()))
        assert len(live_audio.routes) == 1
        if mode == "ready":
            assert current is route and not route.closed
            return

        assert route.closed and current is not route
        assert await asyncio.wait_for(reader.read(4096), 1) == b""
        assert not current.ready
        # Late readiness for the retired token cannot open the replacement.
        renderer._send(StateChange.PLAYBACK, ready)
        assert not current.ready
        ready.source_token = renderer.current
        renderer._send(StateChange.PLAYBACK, ready)
        assert current.ready and current.cursor == source.frames
        resumed_reader = await current.open(0, None)
        try:
            await resumed_reader.read(32)
            fresh_pcm = b"abcd" * 480
            first_frame = source.frames
            source.offer(fresh_pcm)
            assert await asyncio.wait_for(resumed_reader.read(4096), 1) == (
                RECORD.pack(first_frame, 480, len(fresh_pcm)) + fresh_pcm
            )
        finally:
            await resumed_reader.aclose()
    finally:
        await reader.aclose()
        await hold.release()


async def test_live_renderer_restart_keeps_capture_and_input_ownership(
    renderer, direct, live_audio
):
    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    listener = Listener()
    hold = await direct.acquire("Bluetooth", listener, seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    route = next(iter(live_audio.routes.values()))
    await renderer.restart()
    source.offer(bytes(480 * 4))
    await asyncio.sleep(1.2)
    assert hold.active and not source.closed and listener.revoked == []
    assert source.frames == 480 and source.epoch == 1
    assert route.closed and len(live_audio.routes) == 1
    assert next(iter(live_audio.routes.values())).id != route.id
    await hold.release()


async def test_live_source_closed_during_reconnect_releases_the_renderer(
    renderer, direct, live_audio, arbiter, monkeypatch
):
    monkeypatch.setattr(renderer_player, "IDLE_RELEASE_TIMEOUT_S", 0.05)
    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    listener = Listener()
    hold = await direct.acquire("AirPlay", listener, seekable=False)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(SETTLE_S)
    enqueued = _enqueued(renderer)
    opening, proceed = asyncio.Event(), asyncio.Event()
    open_session = renderer.send_session_open

    async def delayed_open(*args, **kwargs):
        opening.set()
        await proceed.wait()
        await open_session(*args, **kwargs)

    monkeypatch.setattr(renderer, "send_session_open", delayed_open)
    try:
        await renderer.restart()
        await asyncio.wait_for(opening.wait(), 1)
        refresh = hold._live_task
        source.close()
        proceed.set()
        await asyncio.wait_for(asyncio.shield(refresh), 1)
        await asyncio.sleep(SETTLE_S)

        assert live_audio.routes == {}
        assert _enqueued(renderer) == enqueued
        assert renderer.pool.get(renderer.RENDERER_ID) is None
        assert renderer.session_id is None
        assert not hold.active and not arbiter.held_by_plugin
        assert listener.revoked == [RevokeReason.IDLE]
    finally:
        proceed.set()
        await hold.release()


async def test_live_command_failure_retries_without_fatal_input_error(
    renderer, direct, live_audio, monkeypatch
):
    from kalinka_server.renderer_sessions import SessionNotActive

    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    listener = Listener()
    hold = await direct.acquire("Bluetooth", listener, seekable=False)
    enqueue = hold._player._session.enqueue_source
    calls = 0

    async def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SessionNotActive("socket lost during enqueue")
        await enqueue(*args, **kwargs)

    monkeypatch.setattr(hold._player._session, "enqueue_source", fail_once)
    await hold.play_live(source, _connect_track()[1])
    await asyncio.sleep(0.7)
    assert calls == 2 and hold.active and not source.closed
    assert len(live_audio.routes) == 1
    assert listener.revoked == []
    assert not any(state.state == PlayerStateEnum.ERROR for state in listener.states)
    await hold.release()


async def test_live_pending_append_cannot_claim_a_fallback_renderer(
    renderer, direct, live_audio
):
    from kalinka_server.renderer_sessions import CloseReason

    other = _second_renderer(renderer)
    other.announce_capabilities(OutputCapabilities(live_pcm=1))
    source = live_audio.for_plugin("qobuz").create_pcm(PcmFormat(48000))
    listener = Listener()
    hold = await direct.acquire("Bluetooth", listener, seekable=False)
    await hold.play_live(source, _connect_track()[1])
    # Close synchronously before the queued append can run, then let the
    # registry's ordinary fallback choose a different connected renderer.
    renderer.registry.disconnect(renderer.RENDERER_ID, renderer, clean=False)
    await hold._player._session.close(CloseReason.RENDERER_LOST)
    renderer.registry.select("rid-b")
    await asyncio.sleep(0.5)
    assert hold.active and not source.closed
    assert _enqueued(other) == [] and not live_audio.routes
    assert not any(state.state == PlayerStateEnum.ERROR for state in listener.states)
    await hold.release()


async def test_a_queued_source_is_sent_anew_when_its_conversion_changed(renderer, direct):
    hold = await _hold_and_play(direct, Listener())
    await hold.set_next(*_connect_track("222"))
    await asyncio.sleep(SETTLE_S)
    queued = hold._queued.stream_id
    sent = len(_enqueued(renderer))

    await hold._send_anew(OutdatedStreams(None, 0, frozenset({queued + 1000})))
    assert hold._queued.stream_id == queued
    await hold._send_anew(OutdatedStreams(None, 0, frozenset({queued})))
    await asyncio.sleep(SETTLE_S)
    assert hold._queued.stream_id != queued
    assert _enqueued(renderer)[sent:] == ["https://streaming.qobuz.test/222"]
    await hold.release()


async def test_a_queued_source_the_renderer_just_switched_to_is_sent_anew(
    renderer, direct
):
    listener = Listener()
    hold = await _hold_and_play(direct, listener)
    source, track = _connect_track("222")
    await hold.set_next(source, track)
    await asyncio.sleep(SETTLE_S)
    sent = len(_enqueued(renderer))

    await hold._send_anew(OutdatedStreams(hold._queued.stream_id, 0, frozenset()))
    await asyncio.sleep(SETTLE_S)
    assert _enqueued(renderer)[sent:] == [source.source.url]
    assert listener.started_next == [track]
    await hold.release()
