"""The queue plays what a renderer cannot through the transcoder."""

import asyncio
from dataclasses import replace
from unittest.mock import Mock

import pytest
from kalinka_plugin_sdk import EventEmitter, TrackUnavailableEvent
from kalinka_plugin_sdk.datamodel import Album, EntityId, EntityType, PlayerStateEnum, Track
from kalinka_plugin_sdk.inputmodule import DirectUrl, SmbUrl, TrackSource
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.media_formats import MediaFormat, PlayableFormats
from kalinka_server.playqueue import PlayQueueImpl
from kalinka_server.renderer_registry import RendererRegistry
from kalinka_server.renderer_sessions import SessionPool
from kalinka_server.transcoded_sources import TranscodedSources
from kalinka_server.transcoding_settings import TranscodeMode, TranscodingSettings

from tests.fake_track_sources import FakeTrackSources
from tests.fake_transcoder import FakeTranscoder
from tests.sim_renderer import SimRenderer


async def _source(track_id: EntityId) -> TrackSource:
    if track_id.id == "shared":
        return TrackSource(source=SmbUrl(url="smb://nas/m/a.flac"), format="audio/flac")
    format = "audio/dsd" if track_id.id.startswith("dsd") else "audio/flac"
    return TrackSource(source=DirectUrl(url=f"http://h/{track_id.id}"), format=format)


def _tracks(*names: str) -> list[Track]:
    ids = [EntityId(id=name, type=EntityType.TRACK, source="lib") for name in names]
    return [
        Track(id=e, title=e.id, duration=200, album=Album(id=e, title="album"))
        for e in ids
    ]


@pytest.fixture
def renderer():
    registry = RendererRegistry(offline_timeout_s=30.0)
    pool = SessionPool(registry, "test-server-id")
    registry.set_on_removed(pool.handle_renderer_removed)
    sim = SimRenderer(registry, pool)
    sim.server_addr = ("10.0.0.1", 8000)
    sim.formats = PlayableFormats((MediaFormat("audio/flac"),))
    sim.connect()
    return sim


@pytest.fixture
def transcoder():
    return FakeTranscoder()


@pytest.fixture
def emitter():
    return Mock(spec=EventEmitter)


@pytest.fixture
def modes():
    return {}


@pytest.fixture
def transcoded(transcoder, modes):
    return TranscodedSources(
        transcoder,
        lambda renderer_id: TranscodingSettings(
            mode=modes.get(renderer_id, TranscodeMode.automatic)
        ),
        lambda _: None,
    )


@pytest.fixture
async def queue(renderer, transcoded, emitter):
    queue = PlayQueueImpl(
        KalinkaConfig(),
        emitter,
        renderer.registry,
        renderer.pool,
        sources=FakeTrackSources(default=_source),
        transcoded=transcoded,
    )
    async with queue:
        yield queue
    await transcoded.close()


async def settled() -> None:
    await asyncio.sleep(0.2)


def sent(renderer):
    return [
        c.enqueue_source.source
        for c in renderer.commands
        if c.WhichOneof("op") == "enqueue_source"
    ]


def operations(renderer):
    return [c.WhichOneof("op") for c in renderer.commands]


def refusals(emitter):
    return [
        call.args[0].reason
        for call in emitter.dispatch.call_args_list
        if isinstance(call.args[0], TrackUnavailableEvent) and call.args[0].unavailable
    ]


async def test_only_what_the_renderer_cannot_play_is_transcoded(
    queue, renderer, transcoder
):
    await queue.add(_tracks("flac", "dsd", "shared"))
    for index in range(3):
        await queue.play(index)
        await settled()

    direct, converted, shared = sent(renderer)
    assert direct.uri == "http://h/flac"
    for source in (converted, shared):
        assert source.uri.startswith("http://10.0.0.1:8010/stream/")
        assert source.mime_type == "audio/flac"
    assert [source.uri for source, _ in transcoder.opened] == [
        "http://h/dsd",
        "smb://nas/m/a.flac",
    ]
    assert [stream.closed for stream in transcoder.streams] == [True, False]
    await queue.stop()
    await settled()
    assert transcoder.streams[1].closed


async def test_without_a_transcoder_the_track_is_passed_over_until_there_is_one(
    queue, renderer, transcoder, emitter
):
    transcoder.available = False
    queue._renderer_may_have_changed()
    await queue.add(_tracks("dsd", "shared", "flac"))
    await queue.play()
    await settled()

    assert [source.uri for source in sent(renderer)] == ["http://h/flac"]
    assert refusals(emitter) == [
        "Sim Renderer cannot play DSD",
        "Sim Renderer needs the transcoder to play from a network share, "
        "and it is off or not running",
    ]

    transcoder.become(True)
    await settled()
    assert not queue._unavailable_indices


async def test_the_queues_track_tells_the_rate_a_plugin_leaves_out(
    queue, renderer, transcoder
):
    queue._sources.keeps_format = lambda source: True
    (track,) = _tracks("flac")
    await queue.add([track.model_copy(update={"sample_rate": 192000})])
    record = renderer.registry.get(renderer.registry.active_id())
    renderer.registry.update_capabilities(
        record.renderer_id,
        record.session,
        replace(record.capabilities, output_rates=(48000,)),
    )
    await queue.play()
    await settled()
    ((_, output),) = transcoder.opened
    assert output.max_sample_rate_hz == 48000


async def test_turning_it_off_and_on_again_holds_from_the_next_play(
    queue, renderer, transcoder, transcoded, modes
):
    renderer_id = renderer.registry.active_id()
    modes[renderer_id] = TranscodeMode.disabled
    transcoded.settings_changed()
    await queue.add(_tracks("dsd", "flac"))
    await queue.play()
    await settled()
    assert [source.uri for source in sent(renderer)] == ["http://h/flac"]
    assert queue._unavailable_indices

    modes[renderer_id] = TranscodeMode.enabled
    transcoded.settings_changed()
    await settled()
    assert not queue._unavailable_indices
    await queue.play(1)
    await settled()
    assert [source.uri for source, _ in transcoder.opened] == ["http://h/flac"]


async def test_the_state_joins_the_transcoders_and_the_renderers(queue, renderer):
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    renderer.report_position(5000)
    await settled()

    state = await queue.get_playback_state()
    assert state.mime_type == "audio/dsd"
    assert state.audio_info.sample_rate == 2822400
    assert state.audio_info.output.signal_path.steps[0].kind == "dsd_to_pcm"


async def test_seeking_converts_the_track_anew_from_there(queue, renderer, transcoder):
    await queue.add(_tracks("dsd", "dsd2"))
    await queue.play()
    await settled()

    await queue.seek(90_000)
    await settled()

    assert "seek" not in operations(renderer)
    assert [source.start_offset_ms for source, _ in transcoder.opened] == [0, 90_000]
    assert [source.start_offset_ms for source in sent(renderer)] == [0, 0]
    assert [stream.closed for stream in transcoder.streams] == [True, False]
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING
    assert 90_000 <= state.position < 92_000
    assert queue.current_track_id == 0


async def test_seeking_to_the_end_leaves_something_to_play(queue, transcoder):
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    await queue.seek(200_000)
    await settled()
    assert transcoder.opened[-1][0].start_offset_ms == 199_899


@pytest.mark.parametrize("paused", [False, True])
async def test_a_source_that_cannot_be_sought_plays_on(
    queue, renderer, transcoder, paused
):
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    if paused:
        await queue.pause(True)
        await settled()
    transcoder.streams[0].last_start_offset_ms = None

    await queue.seek(90_000)
    await settled()
    assert len(transcoder.opened) == 1
    state = await queue.get_playback_state()
    assert state.state is (PlayerStateEnum.PAUSED if paused else PlayerStateEnum.PLAYING)
    assert state.position < 5_000


async def test_seeking_a_track_that_has_ended_does_not_restart_it(
    queue, renderer, transcoder
):
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    renderer.finish_current()
    await settled()

    await queue.seek(90_000)
    await settled()
    assert len(transcoder.opened) == 1


async def test_a_paused_track_stays_paused_when_sought(queue, renderer, transcoder):
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    await queue.pause(True)
    await settled()

    await queue.seek(90_000)
    await settled()
    state = await queue.get_playback_state()
    assert (state.state, state.position) == (PlayerStateEnum.PAUSED, 90_000)
    assert len(transcoder.opened) == 1

    await queue.pause(False)
    await settled()
    assert "resume" not in operations(renderer)
    assert transcoder.opened[1][0].start_offset_ms == 90_000
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING


async def test_a_next_track_that_comes_late_does_not_lose_the_place(
    queue, renderer, transcoder
):
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    await queue.pause(True)
    await settled()
    await queue.seek(90_000)
    next_track = _tracks("flac")[0]
    queue._track_player.append(99, await _source(next_track.id))
    await settled()
    assert sent(renderer)[-1].uri == "http://h/flac"

    await queue.pause(False)
    await settled()
    assert transcoder.opened[-1][0].start_offset_ms == 90_000


async def test_a_long_pause_gives_up_the_next_track_too(queue, transcoder, monkeypatch):
    monkeypatch.setattr("kalinka_server.renderer_player.PAUSE_RELEASE_TIMEOUT_S", 0.5)
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    queue._track_player.append(99, await _source(_tracks("dsd2")[0].id))
    await settled()

    await queue.pause(True)
    await settled()
    assert [stream.closed for stream in transcoder.streams] == [False, False]
    await asyncio.sleep(0.6)
    assert [stream.closed for stream in transcoder.streams] == [True, True]


def take_in_slowly(transcoder, seconds: float) -> None:
    begin = transcoder.begin

    async def slowly(source, output):
        await asyncio.sleep(seconds)
        return await begin(source, output)

    transcoder.begin = slowly


async def test_a_track_slow_to_be_taken_in_keeps_the_idle_session(
    queue, renderer, transcoder, monkeypatch
):
    monkeypatch.setattr("kalinka_server.renderer_player.IDLE_RELEASE_TIMEOUT_S", 0.3)
    await queue.add(_tracks("dsd", "dsd2"))
    await queue.play()
    await settled()
    take_in_slowly(transcoder, 0.8)

    renderer.finish_current()
    await asyncio.sleep(1.2)

    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING
    assert queue.current_track_id == 1


async def test_a_session_that_ends_as_a_track_is_taken_in_leaves_no_stream(
    queue, transcoder
):
    take_in_slowly(transcoder, 0.2)
    await queue.add(_tracks("dsd"))
    await queue.play()
    await asyncio.sleep(0.1)
    await queue._track_player._session.close()
    await asyncio.sleep(0.3)
    assert [stream.closed for stream in transcoder.streams] == [True]


@pytest.fixture
def distant(renderer, monkeypatch):
    """The renderer hears of a command only after it was sent."""
    execute = type(renderer).send_command

    async def later(self, session_id, command):
        loop = asyncio.get_running_loop()
        loop.call_later(
            0.02, lambda: loop.create_task(execute(self, session_id, command))
        )

    monkeypatch.setattr(type(renderer), "send_command", later)


@pytest.mark.usefixtures("distant")
async def test_a_seek_while_another_is_carried_out_is_not_lost(queue, transcoder):
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    take_in_slowly(transcoder, 0.3)
    for position in (90_000, 110_000, 120_000):
        await queue.seek(position)
        await asyncio.sleep(0.1)
    await asyncio.sleep(1)

    assert [s.start_offset_ms for s, _ in transcoder.opened] == [0, 90_000, 120_000]
    assert [stream.closed for stream in transcoder.streams] == [True, True, False]
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING
    assert 120_000 <= state.position < 122_000


@pytest.mark.usefixtures("distant")
async def test_a_seek_right_after_next_is_for_the_next_track(queue, transcoder):
    await queue.add(_tracks("flac", "dsd"))
    await queue.play()
    await settled()
    take_in_slowly(transcoder, 0.3)
    await queue.next()
    await asyncio.sleep(0.1)
    await queue.seek(120_000)
    await asyncio.sleep(1)

    assert queue.current_track_id == 1
    assert [s.start_offset_ms for s, _ in transcoder.opened] == [0, 120_000]


async def test_a_track_the_renderer_plays_is_sought_as_ever(queue, renderer):
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    await queue.seek(90_000)
    await settled()
    assert operations(renderer)[-1] == "seek"
