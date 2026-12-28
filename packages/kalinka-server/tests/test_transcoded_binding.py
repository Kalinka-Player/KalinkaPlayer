"""The queue plays what a renderer cannot through the transcoder."""

import asyncio
from dataclasses import replace
from unittest.mock import Mock

import pytest
from kalinka_plugin_sdk import EventEmitter, PlaybackErrorEvent, TrackUnavailableEvent
from kalinka_plugin_sdk.datamodel import Album, EntityId, EntityType, PlayerStateEnum, Track
from kalinka_plugin_sdk.events import PlaybackStateChangedEvent
from kalinka_plugin_sdk.inputmodule import DirectUrl, SmbUrl, TrackSource
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.media_formats import MediaFormat, PlayableFormats
from kalinka_server.playqueue import PlayQueueImpl
from kalinka_server.renderer_registry import RendererRegistry
from kalinka_server.renderer_sessions import SessionPool
from kalinka_server.transcoded_sources import TranscodedSources
from kalinka_server.transcoding_settings import (
    TranscodeFormat,
    TranscodeMode,
    TranscodeRate,
    TranscodingSettings,
)

from tests.fake_track_sources import FakeTrackSources
from tests.fake_transcoder import FakeTranscoder
from tests.sim_renderer import SimRenderer


async def _source(track_id: EntityId) -> TrackSource:
    if track_id.id in ("shared", "shared-hires"):
        return TrackSource(
            source=SmbUrl(url="smb://nas/m/a.flac"),
            format="audio/flac",
            sample_rate=192000 if track_id.id == "shared-hires" else None,
        )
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
        getattr(c, op).source
        for c in renderer.commands
        if (op := c.WhichOneof("op")) in ("enqueue_source", "set_source")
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


async def test_turning_it_off_and_on_again_offers_every_track_anew(
    queue, renderer, transcoder, transcoded, modes
):
    renderer_id = renderer.registry.active_id()
    modes[renderer_id] = TranscodeMode.disabled
    transcoded.settings_changed(renderer.registry.active_id())
    await queue.add(_tracks("dsd", "flac"))
    await queue.play()
    await settled()
    assert [source.uri for source in sent(renderer)] == ["http://h/flac"]
    assert queue._unavailable_indices

    modes[renderer_id] = TranscodeMode.enabled
    transcoded.settings_changed(renderer.registry.active_id())
    await settled()
    assert not queue._unavailable_indices
    assert [source.uri for source, _ in transcoder.opened] == ["http://h/flac"]


def set_mode(renderer, transcoded, modes, mode: TranscodeMode) -> None:
    modes[renderer.registry.active_id()] = mode
    transcoded.settings_changed(renderer.registry.active_id())


async def test_a_changed_setting_restarts_the_playing_track_where_it_is(
    queue, renderer, transcoder, transcoded, modes
):
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    renderer.report_position(60_000)
    await settled()
    assert (await queue.get_playback_state()).transcoded is None

    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    ((source, _),) = transcoder.opened
    assert 60_000 <= source.start_offset_ms < 62_000
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING
    assert 60_000 <= state.position < 62_000
    assert state.transcoded.model_dump() == {
        "mime_type": "audio/flac",
        "audio_codec": "flac",
        "sample_rate": 176400,
        "channels": 2,
        "bits_per_sample": 24,
    }

    set_mode(renderer, transcoded, modes, TranscodeMode.disabled)
    await settled()
    assert sent(renderer)[-1].uri == "http://h/flac"
    assert 60_000 <= sent(renderer)[-1].start_offset_ms < 63_000
    assert transcoder.streams[0].closed


@pytest.fixture
def delayed_conversion(transcoder, monkeypatch):
    from kalinka_server import source_routes

    monkeypatch.setattr(source_routes, "_OPEN_WAIT_S", 0.01)
    begin = transcoder.begin
    opening, release = asyncio.Event(), asyncio.Event()

    async def delayed(source, output, **kwargs):
        stream = await begin(source, output, **kwargs)
        if not opening.is_set():
            async def opened():
                opening.set()
                await release.wait()
                return stream

            stream.opened = opened
        return stream

    transcoder.begin = delayed
    return opening, release


@pytest.fixture
def slow_start(delayed_conversion, monkeypatch, modes, renderer):
    from kalinka_server import source_routes

    modes[renderer.RENDERER_ID] = TranscodeMode.enabled
    monkeypatch.setattr(source_routes, "_OPEN_WAIT_S", 5.0)
    return delayed_conversion


async def test_preparing_a_track_is_visible_before_the_renderer_gets_it(
    queue, renderer, slow_start, emitter
):
    opening, release = slow_start
    await queue.add(_tracks("first", "picked"))
    await queue.play(1)
    await asyncio.wait_for(opening.wait(), 1)
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.BUFFERING
    assert state.index == 1 and state.current_track.title == "picked"
    assert state.position == 0 and state.play_id
    assert state.audio_info is state.stream_url is None
    await settled()
    events = [
        call.args[0].state for call in emitter.dispatch.call_args_list
        if isinstance(call.args[0], PlaybackStateChangedEvent)
    ]
    assert events[-1].state is PlayerStateEnum.BUFFERING
    assert events[-1].play_id == state.play_id
    assert not sent(renderer)
    release.set()
    await settled()
    playing = await queue.get_playback_state()
    assert playing.state is PlayerStateEnum.PLAYING
    assert playing.play_id == state.play_id


@pytest.mark.parametrize("command", ["next", "prev", "play", "stop", "clear", "rate"])
async def test_commands_supersede_an_unfinished_track_open(
    queue, renderer, transcoder, transcoded, slow_start, command
):
    opening, _ = slow_start
    await queue.add(_tracks("first", "pending", "last"))
    await queue.play(1)
    await asyncio.wait_for(opening.wait(), 1)
    if command == "rate":
        transcoded.settings_for = lambda _: TranscodingSettings(
            mode=TranscodeMode.enabled, sample_rate=TranscodeRate.r44100
        )
        transcoded.settings_changed(renderer.RENDERER_ID)
    elif command == "play":
        await queue.play(2)
    else:
        await getattr(queue, command)()
    await settled()
    assert transcoder.streams[0].closed
    state = await queue.get_playback_state()
    if command in ("stop", "clear"):
        assert state.state is PlayerStateEnum.STOPPED
        assert not sent(renderer)
    else:
        assert state.state is PlayerStateEnum.PLAYING
        assert state.index == {"prev": 0, "rate": 1}.get(command, 2)
        assert len(sent(renderer)) == 1
        if command == "rate":
            assert transcoder.opened[-1][1].sample_rate_hz == 44100


async def _slow_pick(queue, renderer, slow_start, modes):
    opening, release = slow_start
    modes.clear()
    await queue.add(_tracks("playing", "pending", "picked"))
    await queue.play()
    await settled()
    renderer.report_position(60000)
    modes[renderer.RENDERER_ID] = TranscodeMode.enabled
    await queue.play(1)
    await asyncio.wait_for(opening.wait(), 1)
    return release


async def test_a_late_position_from_the_previous_track_cannot_hide_a_slow_pick(
    queue, renderer, slow_start, modes, transcoder
):
    await _slow_pick(queue, renderer, slow_start, modes)
    renderer.report_position(9000)
    await settled()
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.BUFFERING
    assert (state.index, state.position) == (1, 0)
    assert queue._arbiter.current_state().play_id == state.play_id
    await queue.next()
    await settled()
    assert transcoder.streams[0].closed
    assert queue.current_track_id == 2
    assert (await queue.get_playback_state()).state is PlayerStateEnum.PLAYING


@pytest.mark.parametrize("previous", [False, True])
async def test_switch_renderer_during_open_uses_the_selection_position(
    queue, renderer, slow_start, previous, modes
):
    if previous:
        await _slow_pick(queue, renderer, slow_start, modes)
    else:
        await queue.add(_tracks("pending"))
        await queue.play()
        await asyncio.wait_for(slow_start[0].wait(), 1)
    other = SimRenderer(renderer.registry, renderer.pool, renderer_id="other")
    other.server_addr = renderer.server_addr
    other.formats = renderer.formats
    other.connect()
    await queue.switch_renderer("other")
    await settled()
    (source,) = sent(other)
    assert source.uri == "http://h/pending"
    assert source.start_offset_ms == 0


@pytest.mark.parametrize("sent_meanwhile", [False, True])
async def test_a_setting_that_drops_a_paused_track_leaves_the_pick_opening(
    queue, renderer, slow_start, modes, sent_meanwhile
):
    opening, release = slow_start
    modes.clear()
    await queue.add(_tracks("paused", "picked"))
    await queue.play()
    await settled()
    await queue.pause(True)
    await settled()
    modes[renderer.RENDERER_ID] = TranscodeMode.enabled
    await queue.play(1)
    await asyncio.wait_for(opening.wait(), 1)

    renderer.rebuild()
    if not sent_meanwhile:
        await settled()
    release.set()
    await settled()

    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING and state.index == 1
    assert renderer.current is not None


async def test_interruption_during_open_resumes_the_selection(
    queue, renderer, slow_start, modes, transcoder
):
    await _slow_pick(queue, renderer, slow_start, modes)
    renderer.rebuild()
    await settled()
    assert (await queue.get_playback_state()).index == 1
    assert transcoder.opened[-1][0].start_offset_ms == 0
    assert len(sent(renderer)) == 2


async def test_renderer_restart_during_open_keeps_the_first_selection(
    queue, renderer, slow_start, transcoder
):
    await queue.add(_tracks("picked"))
    await queue.play()
    await asyncio.wait_for(slow_start[0].wait(), 1)
    await renderer.restart()
    await settled()
    assert transcoder.streams[0].closed
    assert (await queue.get_playback_state()).state is PlayerStateEnum.PLAYING
    assert len(sent(renderer)) == 1


async def test_send_failure_during_open_ends_buffering(queue, renderer, slow_start, monkeypatch):
    from kalinka_server.renderer_registry import RendererUnavailable

    async def failed(session_id, command):
        raise RendererUnavailable("Output disconnected")

    await queue.add(_tracks("picked"))
    await queue.play()
    await asyncio.wait_for(slow_start[0].wait(), 1)
    monkeypatch.setattr(renderer, "send_command", failed)
    slow_start[1].set()
    await settled()
    for state in (await queue.get_playback_state(), queue._arbiter.current_state()):
        assert state.state is PlayerStateEnum.ERROR
        assert "Output disconnected" in state.message


@pytest.mark.parametrize("operation", ["remove", "drop_source", "clear"])
async def test_abandoning_the_only_open_releases_the_renderer(
    queue, renderer, slow_start, operation
):
    await queue.add(_tracks("first", "pending"))
    await queue.play(1)
    await asyncio.wait_for(slow_start[0].wait(), 1)
    await settled()
    if operation == "remove":
        await queue.remove([1])
    elif operation == "drop_source":
        await queue.drop_source("lib", gone=True)
    else:
        await queue.clear()
    await settled()
    assert (await queue.get_playback_state()).state is PlayerStateEnum.STOPPED
    assert queue._arbiter.current_state().state is PlayerStateEnum.STOPPED
    assert renderer.session_id is None
    assert not sent(renderer)


@pytest.mark.parametrize("event", ["position", "error", "seek"])
async def test_selection_stays_buffering_until_renderer_switches(
    queue, renderer, slow_start, modes, transcoder, monkeypatch, event
):
    release = await _slow_pick(queue, renderer, slow_start, modes)
    sending, resume = asyncio.Event(), asyncio.Event()
    send = renderer.send_command

    async def delayed(session_id, command):
        sending.set()
        await resume.wait()
        await send(session_id, command)

    monkeypatch.setattr(renderer, "send_command", delayed)
    pending = await queue.get_playback_state()
    release.set()
    await asyncio.wait_for(sending.wait(), 1)
    target = 120000 if event == "seek" else 0
    try:
        if event == "error":
            renderer.fail_current()
        elif event == "seek":
            await queue.seek(target)
        else:
            renderer.report_position(61000)
        await settled()
        for state in (await queue.get_playback_state(), queue._arbiter.current_state()):
            assert state.state is PlayerStateEnum.BUFFERING
            assert state.play_id == pending.play_id
            assert (state.index, state.position) == (1, target)
            assert state.audio_info is None
    finally:
        resume.set()
    await settled()
    playing = await queue.get_playback_state()
    assert playing.state is PlayerStateEnum.PLAYING and playing.index == 1
    assert target <= playing.position < target + 1000
    if event == "seek":
        assert [s.start_offset_ms for s, _ in transcoder.opened] == [0, target]
    else:
        assert len(transcoder.opened) == 1
        assert playing.play_id == pending.play_id


async def test_retired_source_cannot_change_the_position_after_a_switch(
    queue, renderer, slow_start, modes
):
    from kalinka_server.renderer_proto import renderer_pb2 as rp

    release = await _slow_pick(queue, renderer, slow_start, modes)
    previous = renderer.current
    release.set()
    await settled()
    assert previous != renderer.current
    renderer.position_ms = 61000
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, previous)
    await settled()
    for state in (await queue.get_playback_state(), queue._arbiter.current_state()):
        assert state.index == 1 and state.position < 1000


@pytest.mark.parametrize("prefetch", [False, True])
async def test_disabling_conversion_during_dsd_open_rechecks_playability(
    queue, renderer, modes, transcoded, emitter, prefetch, transcoder
):
    opening = asyncio.Event()

    async def delayed(*args, **kwargs):
        opening.set()
        await asyncio.Future()

    transcoder.begin = delayed
    await queue.add(_tracks("flac", "dsd"))
    if prefetch:
        await queue.play()
        await settled()
        await queue.play_next(1)
    else:
        await queue.play(1)
    await asyncio.wait_for(opening.wait(), 1)
    set_mode(renderer, transcoded, modes, TranscodeMode.disabled)
    await settled()
    assert refusals(emitter) == [_DSD_DISABLED]
    errors = [
        c.args[0].message for c in emitter.dispatch.call_args_list
        if isinstance(c.args[0], PlaybackErrorEvent)
    ]
    assert errors == ([] if prefetch else [_DSD_DISABLED])
    assert [s.uri for s in sent(renderer)] == (["http://h/flac"] if prefetch else [])
    expected = PlayerStateEnum.PLAYING if prefetch else PlayerStateEnum.STOPPED
    assert (await queue.get_playback_state()).state is expected


async def test_slow_prefetch_does_not_hide_the_playing_track_or_block_a_pick(
    queue, renderer, transcoder, slow_start, modes
):
    opening, _ = slow_start
    modes.clear()
    await queue.add(_tracks("playing", "prefetch", "picked"))
    await queue.play()
    await settled()
    modes[renderer.RENDERER_ID] = TranscodeMode.enabled
    await queue.play_next(1)
    await asyncio.wait_for(opening.wait(), 1)
    await settled()
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING and state.index == 0
    await queue.play(2)
    await settled()
    assert transcoder.streams[0].closed
    assert queue.current_track_id == 2
    assert len(sent(renderer)) == 2


async def test_a_delayed_conversion_replaces_only_after_open(
    queue, renderer, transcoder, transcoded, modes, delayed_conversion
):
    opening, release = delayed_conversion
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    renderer.report_position(60000)
    await settled()
    old = renderer.current
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await asyncio.wait_for(opening.wait(), 1)
    await asyncio.sleep(0.04)
    assert renderer.current == old
    assert operations(renderer) == ["enqueue_source"]
    release.set()
    await settled()
    assert operations(renderer) == ["enqueue_source", "set_source"]
    assert renderer.current != old
    assert not transcoder.streams[0].closed


async def test_a_plain_stop_supersedes_a_slow_conversion(
    queue, renderer, transcoded, modes, delayed_conversion
):
    opening, release = delayed_conversion
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await asyncio.wait_for(opening.wait(), 1)

    renderer.rebuild(resumable=False)
    await settled()
    assert not queue._resolution.active
    release.set()
    await settled()

    assert "set_source" not in operations(renderer)
    assert renderer.current is None
    assert (await queue.get_playback_state()).state is PlayerStateEnum.STOPPED


@pytest.mark.parametrize("command", ["play", "revert", "stop", "seek"])
async def test_transport_commands_supersede_a_slow_conversion(
    queue, renderer, transcoder, transcoded, modes, delayed_conversion, command
):
    opening, _ = delayed_conversion
    await queue.add(_tracks("flac", "next"))
    await queue.play()
    await settled()
    old = renderer.current
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await asyncio.wait_for(opening.wait(), 1)
    if command == "play":
        await queue.play(1)
    elif command == "seek":
        await queue.seek(35000)
    elif command == "stop":
        await queue.stop()
    else:
        set_mode(renderer, transcoded, modes, TranscodeMode.automatic)
    await settled()
    assert transcoder.streams[0].closed
    assert "set_source" not in operations(renderer)
    if command == "play":
        assert queue.current_track_id == 1
    elif command == "stop":
        assert renderer.current is None
    else:
        assert renderer.current == old
        if command == "seek":
            assert renderer.position_ms == 35000


async def test_a_failed_conversion_keeps_the_playing_stream(
    queue, renderer, transcoder, transcoded, modes
):
    from kalinka_server.transcoder_client import TranscodeRefused

    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    old = renderer.current
    transcoder.unreadable = TranscodeRefused("unreadable", "Unavailable")
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    assert renderer.current == old
    assert operations(renderer) == ["enqueue_source"]
    assert transcoder.streams[0].closed
    assert not queue._resolution.active


@pytest.fixture
async def switch_in_progress(queue, renderer, transcoded, modes, delayed_conversion):
    opening, release = delayed_conversion
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    renderer.report_position(35000)
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await asyncio.wait_for(opening.wait(), 1)
    return release


async def test_a_new_rate_supersedes_a_slow_switch(
    renderer, transcoder, transcoded, switch_in_progress
):
    transcoded.settings_for = lambda _: TranscodingSettings(
        mode=TranscodeMode.enabled, sample_rate=TranscodeRate.r44100
    )
    transcoded.settings_changed(renderer.RENDERER_ID)
    await settled()
    assert [stream.closed for stream in transcoder.streams] == [True, False]
    assert transcoder.opened[-1][1].sample_rate_hz == 44100
    switch_in_progress.set()
    await settled()
    assert operations(renderer) == ["enqueue_source", "set_source"]


async def test_pause_waits_for_renderer_before_reconsidering_a_slow_switch(
    queue, renderer, transcoder, switch_in_progress, monkeypatch
):
    send = renderer.send_command
    pauses = asyncio.Queue()

    async def delayed_pause(session, command):
        if command.WhichOneof("op") == "pause":
            pauses.put_nowait((session, command))
        else:
            await send(session, command)

    monkeypatch.setattr(renderer, "send_command", delayed_pause)
    await queue.pause(True)
    paused = await asyncio.wait_for(pauses.get(), 1)
    await settled()
    assert [stream.closed for stream in transcoder.streams] == [True]
    assert operations(renderer) == ["enqueue_source"]
    await send(*paused)
    await settled()
    assert (await queue.get_playback_state()).state is PlayerStateEnum.PAUSED
    await queue.pause(False)
    await settled()
    assert len(transcoder.opened) == 2
    assert transcoder.opened[-1][0].start_offset_ms == 35000
    assert (await queue.get_playback_state()).state is PlayerStateEnum.PLAYING


async def test_reopening_output_during_a_slow_switch_retains_playback(
    queue, renderer, transcoder, switch_in_progress
):
    await queue.reopen_output(renderer.RENDERER_ID)
    await settled()
    assert [stream.closed for stream in transcoder.streams] == [True, False]
    assert 35000 <= transcoder.opened[-1][0].start_offset_ms < 36000
    assert (await queue.get_playback_state()).state is PlayerStateEnum.PLAYING


async def test_renderer_pause_during_a_slow_switch_defers_conversion_to_resume(
    queue, transcoder, switch_in_progress
):
    await queue._track_player._session.pause()
    await settled()
    assert [stream.closed for stream in transcoder.streams] == [True]
    assert (await queue.get_playback_state()).state is PlayerStateEnum.PAUSED
    await queue.pause(False)
    await settled()
    assert [stream.closed for stream in transcoder.streams] == [True, False]
    assert (await queue.get_playback_state()).state is PlayerStateEnum.PLAYING


async def test_a_slow_switch_never_replays_seconds_of_audio(
    queue, renderer, transcoder, transcoded, modes, delayed_conversion
):
    opening, release = delayed_conversion
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await asyncio.wait_for(opening.wait(), 1)
    renderer.report_position(5000)
    await settled()
    release.set()
    await settled()
    assert transcoder.streams[0].closed
    assert 5000 <= transcoder.opened[-1][0].start_offset_ms < 6000
    assert operations(renderer) == ["enqueue_source", "set_source"]


@pytest.mark.parametrize("retry_ms,correction_ms", [(0, 0), (100, 0), (0, 20)])
async def test_slow_rate_change_retries_at_the_expected_playback_position(
    queue, renderer, transcoder, transcoded, modes, monkeypatch, retry_ms, correction_ms
):
    from kalinka_server import renderer_player

    monkeypatch.setattr(renderer_player, "_SWITCH_DRIFT_MS", 40)
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    renderer.report_position(15000)
    begin = transcoder.begin
    started = asyncio.get_running_loop().time()

    async def slow_open(*args, **kwargs):
        delay = 100 if len(transcoder.opened) == 1 else retry_ms
        await asyncio.sleep(delay / 1000)
        if len(transcoder.opened) == 2 and correction_ms:
            elapsed = int((asyncio.get_running_loop().time() - started) * 1000)
            renderer.report_position(15000 + elapsed - correction_ms)
        return await begin(*args, **kwargs)

    transcoder.begin = slow_open
    transcoded.settings_for = lambda _: TranscodingSettings(
        mode=TranscodeMode.enabled, sample_rate=TranscodeRate.r44100
    )
    transcoded.settings_changed(renderer.RENDERER_ID)
    async with asyncio.timeout(1):
        while "set_source" not in operations(renderer):
            await asyncio.sleep(0.005)
    elapsed = (asyncio.get_running_loop().time() - started) * 1000
    assert [s.closed for s in transcoder.streams] == [True, True, False]
    target = transcoder.opened[-1][0].start_offset_ms
    assert 15000 + elapsed - 50 <= target <= 15000 + elapsed + 5


async def test_a_setting_that_changes_nothing_for_the_track_leaves_it_alone(
    queue, renderer, transcoded, modes
):
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    set_mode(renderer, transcoded, modes, TranscodeMode.disabled)
    await settled()
    assert len(sent(renderer)) == 1


async def test_a_paused_track_takes_up_a_changed_setting_as_it_resumes(
    queue, renderer, transcoder, transcoded, modes
):
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    await queue.pause(True)
    await settled()

    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    assert not transcoder.opened
    await queue.seek(90_000)
    await settled()
    state = await queue.get_playback_state()
    assert (state.state, state.position) == (PlayerStateEnum.PAUSED, 90_000)

    await queue.pause(False)
    await settled()
    assert transcoder.opened[0][0].start_offset_ms == 90_000


async def test_a_changed_setting_fetches_only_the_next_track_again(
    queue, renderer, transcoder, transcoded, modes
):
    await queue.add(_tracks("dsd", "flac"))
    await queue.play()
    await settled()
    await queue.play_next(1)
    await settled()
    assert [s.uri for s in sent(renderer)][1:] == ["http://h/flac"]

    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    assert [source.uri for source, _ in transcoder.opened] == [
        "http://h/dsd",
        "http://h/flac",
    ]
    assert not transcoder.streams[0].closed
    assert queue.current_track_id == 0


@pytest.mark.parametrize("converted", [True, False])
async def test_rate_switch_waiting_for_output_keeps_buffering_at_the_resume_position(
    queue, renderer, transcoded, modes, converted, monkeypatch
):
    from kalinka_server.renderer_proto import renderer_pb2 as rp

    if not converted:
        modes[renderer.RENDERER_ID] = TranscodeMode.enabled
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    renderer.report_position(60000)
    before = await queue.get_playback_state()
    renderer.buffering = True
    emit = renderer._emit_state
    monkeypatch.setattr(renderer, "_emit_state", lambda *args: None)
    mode = TranscodeMode.enabled if converted else TranscodeMode.disabled
    set_mode(renderer, transcoded, modes, mode)
    await settled()
    announced = await queue.get_playback_state()
    assert announced.state is PlayerStateEnum.BUFFERING
    assert announced.play_id and announced.play_id != before.play_id
    assert 60000 <= announced.position < 61000
    assert queue._arbiter.current_state().play_id == announced.play_id

    emit(rp.PLAYBACK_STATE_PREPARING, renderer.current)
    await settled()
    for state in (await queue.get_playback_state(), queue._arbiter.current_state()):
        assert state.state is PlayerStateEnum.BUFFERING
        assert state.play_id == announced.play_id
        assert state.position == announced.position

    renderer.format_known = True
    renderer.position_ms = renderer.start_offsets[renderer.current]
    emit(rp.PLAYBACK_STATE_PLAYING, renderer.current)
    await settled()
    playing = await queue.get_playback_state()
    assert playing.state is PlayerStateEnum.PLAYING
    assert playing.play_id == announced.play_id
    assert announced.position <= playing.position < announced.position + 1000


async def test_a_setting_changed_again_as_the_track_restarts_keeps_the_place(
    queue, renderer, transcoder, transcoded, modes
):
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    renderer.report_position(60_000)
    await settled()
    renderer.buffering = True
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    set_mode(renderer, transcoded, modes, TranscodeMode.disabled)
    await settled()
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    assert len(sent(renderer)) == 4
    assert all(60_000 <= s.start_offset_ms < 63_000 for s, _ in transcoder.opened)
    assert 60_000 <= sent(renderer)[2].start_offset_ms < 63_000


async def test_a_changed_setting_does_not_cancel_a_track_just_picked(
    queue, renderer, transcoded, modes
):
    tracks = _tracks("flac", "next", "picked")
    released = asyncio.Event()

    async def slowly() -> TrackSource:
        await released.wait()
        return await _source(tracks[2].id)

    queue._sources.serve(tracks[2].id, slowly)
    await queue.add(tracks)
    await queue.play()
    await settled()
    await queue.play(2)
    await asyncio.sleep(0.05)
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    released.set()
    await settled()
    assert queue.current_track_id == 2
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING


async def test_a_picked_track_that_does_not_play_leaves_the_change_to_the_one_playing(
    queue, renderer, transcoder, transcoded, modes
):
    tracks = _tracks("flac", "picked")
    released = asyncio.Event()

    async def fails_slowly() -> TrackSource:
        await released.wait()
        raise RuntimeError("gone")

    queue._sources.serve(tracks[1].id, fails_slowly)
    await queue.add(tracks)
    await queue.play()
    await settled()
    await queue.play(1)
    await asyncio.sleep(0.05)
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    assert not transcoder.opened
    released.set()
    await settled()
    assert queue.current_track_id == 0
    assert [source.uri for source, _ in transcoder.opened] == ["http://h/flac"]


async def test_a_radio_station_plays_on_when_settings_change(
    queue, renderer, transcoder, transcoded, modes
):
    renderer.duration_ms = None
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    renderer.report_position(600_000)
    await settled()
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await settled()
    assert not transcoder.opened
    assert len(sent(renderer)) == 1


async def test_settings_changed_while_the_link_is_down_wait_for_it(
    queue, renderer, transcoder, transcoded, modes
):
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    renderer.report_position(60_000)
    await settled()
    renderer.drop_link()
    modes[renderer.RENDERER_ID] = TranscodeMode.enabled
    transcoded.settings_changed(renderer.RENDERER_ID)
    await settled()
    state = await queue.get_playback_state()
    assert state.state is not PlayerStateEnum.ERROR
    assert not transcoder.opened

    await renderer.relink()
    await settled()
    ((source, _),) = transcoder.opened
    assert 60_000 <= source.start_offset_ms < 63_000


async def test_another_outputs_settings_leave_the_track_alone(
    queue, renderer, transcoder, transcoded, modes
):
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    modes[renderer.RENDERER_ID] = TranscodeMode.enabled
    transcoded.settings_changed("another")
    await settled()
    assert not transcoder.opened


async def test_a_track_that_cannot_restart_still_lets_the_next_one_change(
    queue, renderer, transcoder, transcoded, modes, monkeypatch
):
    set_mode(renderer, transcoded, modes, TranscodeMode.enabled)
    await queue.add(_tracks("flac", "next"))
    await queue.play()
    await settled()
    await queue.play_next(1)
    await settled()
    assert len(transcoder.opened) == 2
    monkeypatch.setattr(
        queue._track_player, "_restart_position", lambda stream_id: None
    )
    set_mode(renderer, transcoded, modes, TranscodeMode.disabled)
    await settled()
    assert queue.current_track_id == 0
    assert [stream.closed for stream in transcoder.streams] == [False, True]
    assert sent(renderer)[-1].uri == "http://h/next"


_DSD_DISABLED = (
    "Sim Renderer cannot play DSD. In Audio conversion, set Convert tracks to Automatic to play DSD as PCM."
)


@pytest.mark.parametrize("playable", [False, True])
async def test_disabled_dsd_explains_each_play_attempt_once(
    queue, renderer, transcoded, modes, emitter, playable
):
    set_mode(renderer, transcoded, modes, TranscodeMode.disabled)
    await queue.add(_tracks("dsd-a", "dsd-b", *(["flac"] if playable else [])))
    for attempt in range(1, 3):
        await queue.play(0)
        await settled()
        errors = [
            call.args[0].message
            for call in emitter.dispatch.call_args_list
            if isinstance(call.args[0], PlaybackErrorEvent)
        ]
        assert errors == [_DSD_DISABLED] * attempt
        assert refusals(emitter) == [_DSD_DISABLED] * 2
        assert bool(sent(renderer)) == playable
        if playable:
            assert sent(renderer)[-1].uri == "http://h/flac"


async def test_prefetch_does_not_report_a_playback_error(queue, renderer, transcoded, modes, emitter):
    set_mode(renderer, transcoded, modes, TranscodeMode.disabled)
    await queue.add(_tracks("flac", "dsd-a"))
    await queue.play()
    await settled()
    await queue.play_next(1)
    await settled()
    assert refusals(emitter) == [_DSD_DISABLED]
    assert not any(isinstance(c.args[0], PlaybackErrorEvent) for c in emitter.dispatch.call_args_list)


async def test_disabling_it_stops_a_track_the_renderer_cannot_play(
    queue, renderer, transcoded, modes, emitter
):
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    set_mode(renderer, transcoded, modes, TranscodeMode.disabled)
    await settled()
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.STOPPED
    messages = [
        getattr(call.args[0], "message", None)
        for call in emitter.dispatch.call_args_list
    ]
    assert _DSD_DISABLED in messages


@pytest.mark.parametrize("music_pcm", [0, 2])
@pytest.mark.parametrize("paused", [False, True])
async def test_play_works_after_a_plain_stop_of_a_converted_track(
    queue, renderer, transcoder, music_pcm, paused
):
    """Fixed output stops the renderer until someone presses play."""
    renderer.music_pcm = music_pcm
    renderer.connect()
    await queue.add(_tracks("dsd", "flac"))
    await queue.play()
    await settled()
    if paused:
        await queue.pause(True)
        await settled()

    renderer.rebuild(resumable=False)
    await settled()

    assert (await queue.get_playback_state()).state is PlayerStateEnum.STOPPED
    assert transcoder.streams[-1].closed
    before = len(sent(renderer))
    await queue.play()
    await settled()
    assert len(sent(renderer)) == before + 1
    assert (await queue.get_playback_state()).state is PlayerStateEnum.PLAYING
    assert queue.current_track_id == 0


async def test_a_stop_from_before_a_converted_track_arrived_is_not_its_own(queue, renderer):
    """A graph built as the track arrives first says that it rests."""
    renderer.music_pcm = 2
    renderer.connect()
    renderer.buffering = True
    arrive = renderer._enqueue

    def rest_then_arrive(source) -> None:
        renderer.rebuild()
        arrive(source)

    renderer._enqueue = rest_then_arrive
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()

    assert renderer.current is not None
    assert (await queue.get_playback_state()).state is PlayerStateEnum.BUFFERING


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

    assert [s.start_offset_ms for s, _ in transcoder.opened] == [0, 120_000]
    assert [stream.closed for stream in transcoder.streams] == [True, False]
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

    state = await queue.get_playback_state()
    assert state.index == 1 and state.state is PlayerStateEnum.PLAYING
    assert 120_000 <= state.position < 122_000
    assert [s.start_offset_ms for s, _ in transcoder.opened] == [120_000]


async def test_a_track_the_renderer_plays_is_sought_as_ever(queue, renderer):
    await queue.add(_tracks("flac"))
    await queue.play()
    await settled()
    await queue.seek(90_000)
    await settled()
    assert operations(renderer)[-1] == "seek"


@pytest.mark.parametrize("level", [0, 1, 2])
async def test_vorbis_only_joins_on_a_renderer_with_continuous_vorbis(
    queue, renderer, transcoded, transcoder, level
):
    transcoded.settings_for = lambda _: TranscodingSettings(
        mode=TranscodeMode.enabled, format=TranscodeFormat.vorbis
    )
    renderer.music_pcm = level
    renderer.music_history_by_rate = ((48000, 4711),)
    renderer.formats = PlayableFormats((MediaFormat("audio/ogg", ("vorbis",)),))
    renderer.announce_capabilities(renderer.capabilities)
    renderer.registry.get(renderer.RENDERER_ID).kind = "native"
    await queue.add(_tracks("dsd-a", "dsd-b"))
    await queue.play()
    await settled()
    source = sent(renderer)[0]
    assert source.mime_type == "audio/ogg"
    assert ("?epoch=" in source.uri) == (level >= 2)
    assert transcoder.opened[0][1].max_sample_rate_hz == 48000
    first = transcoder.streams[0]
    if level >= 2:
        assert first.playback is not None
        assert first.offers[0][-1].uri.endswith("dsd-b")
        assert len(sent(renderer)) == 1
        assert not renderer.queued
        await queue.seek(12000)
        await settled()
        assert transcoder.streams[1].playback.history_by_rate == {48000: 4711}
    else:
        assert first.playback is None
        assert not first.offers


@pytest.mark.parametrize("cursor_first", [False, True])
async def test_music_join_and_seek_follow_playout(queue, renderer, transcoder, cursor_first):
    from kalinka_server.audio_proto import audio_pb2
    from kalinka_server.renderer_proto import renderer_pb2 as rp
    from kalinka_server.transcoder_proto import transcoder_pb2 as tp

    renderer.signal_path = audio_pb2.SignalPath(latency_ms=12)
    renderer.signal_path.steps.add(kind="fir", name="Room correction")
    renderer.signal_path.steps.add(kind="volume", name="Volume")
    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a", "dsd-b"))
    await queue.play()
    await settled()
    first = await queue.get_playback_state()
    path = first.audio_info.output.signal_path
    assert [step.kind for step in path.steps] == ["dsd_to_pcm", "fir", "volume"]
    assert path.latency_ms == pytest.approx(12.3)
    (stream,) = transcoder.streams
    after, revision, occurrence, source = stream.offers[0]
    assert source.uri.endswith("dsd-b")
    token = renderer.current
    event = tp.Boundary(
        after=after,
        revision=revision,
        occurrence=occurrence,
        frame=10000,
        input_frame=20001,
        duration_ms=200000,
        last_start_offset_ms=199999,
    )
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, token, 9999)
    if not cursor_first:
        stream.boundaries.put_nowait(event)
    await settled()
    assert (await queue.get_playback_state()).play_id == first.play_id
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, token, 10000)
    if cursor_first:
        stream.boundaries.put_nowait(event)
    await settled()
    second = await queue.get_playback_state()
    assert second.index == 1 and second.play_id != first.play_id
    assert second.audio_info.output.signal_path == path
    assert len(sent(renderer)) == 1
    assert not renderer.queued
    assert renderer.current == token
    renderer.buffering = True
    await queue.seek(90000)
    await settled()
    assert operations(renderer).count("set_source") == 1
    assert renderer.current != token
    assert stream.closed
    assert transcoder.streams[1].playback.session == stream.playback.session
    assert transcoder.streams[1].playback.input_frame == 20001
    (history,) = transcoder.streams[1].playback.history
    assert history.begin == 0 and history.source.uri.endswith("dsd-a")
    assert transcoder.opened[-1][0].uri.endswith("dsd-b")
    renderer._emit_state(rp.PLAYBACK_STATE_FINISHED, token)
    renderer._emit_state(rp.PLAYBACK_STATE_PREPARING, renderer.current)
    await settled()
    preparing = await queue.get_playback_state()
    assert (preparing.position, preparing.play_id, preparing.index) == (90000, second.play_id, 1)
    renderer.format_known = True
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, renderer.current, 0)
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, renderer.current, 44100)
    await asyncio.sleep(0.01)
    playing = await queue.get_playback_state()
    assert 90250 <= playing.position < 90350
    assert playing.play_id == second.play_id
    assert playing.audio_info.output.signal_path == path
    await queue.stop()
    await settled()
    assert all(s.closed for s in transcoder.streams)


async def test_music_seek_keeps_the_sent_format_until_the_replacement_opens(
    queue, renderer, transcoder, monkeypatch
):
    from kalinka_server.renderer_proto import renderer_pb2 as rp
    from kalinka_server.stream_state import AudioFormatInfo

    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a"))
    await queue.play()
    await settled()
    initial = await queue.get_playback_state()
    assert initial.transcoded and initial.audio_info.output.signal_path
    begin = transcoder.begin
    opened = asyncio.Event()

    async def delayed(*args, **kwargs):
        stream = await begin(*args, **kwargs)

        async def wait_for_open():
            await opened.wait()
            stream.output_format = AudioFormatInfo(48000, 2, 16)
            return stream

        stream.opened = wait_for_open
        return stream

    monkeypatch.setattr(transcoder, "begin", delayed)
    renderer.buffering = True
    for target in (37000, 12000):
        await queue.seek(target)
        await settled()
        pending = await queue.get_playback_state()
        assert (pending.state, pending.position) == (PlayerStateEnum.BUFFERING, target)
        assert pending.audio_info.output.signal_path == initial.audio_info.output.signal_path
        assert pending.transcoded == initial.transcoded
    opened.set()
    await settled()
    renderer.format_known = True
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, renderer.current, 0)
    await settled()
    resumed = await queue.get_playback_state()
    assert resumed.transcoded.sample_rate == 48000
    assert resumed.transcoded.bits_per_sample == 16
    await queue.stop()


async def test_paused_and_rapid_music_seeks_preserve_identity(queue, renderer, transcoder):
    renderer.music_pcm = 1
    renderer.formats = PlayableFormats((MediaFormat("audio/wav"), MediaFormat("audio/flac")))
    renderer.announce_capabilities(renderer.capabilities)
    await queue.add(_tracks("dsd-a"))
    await queue.play()
    await settled()
    play_id = (await queue.get_playback_state()).play_id
    assert sent(renderer)[0].mime_type == "application/vnd.kalinka.music-pcm"
    await queue.pause(True)
    await settled()
    await queue.seek(90000)
    await queue.seek(12000)
    await queue.seek(65000)
    await settled()
    state = await queue.get_playback_state()
    assert (state.state, state.position, state.play_id) == (PlayerStateEnum.PAUSED, 65000, play_id)
    assert len(transcoder.streams) == 1
    await queue.pause(False)
    await settled()
    assert transcoder.opened[-1][0].start_offset_ms == 65000
    assert (await queue.get_playback_state()).play_id == play_id
    await queue.seek(0)
    await settled()
    state = await queue.get_playback_state()
    assert state.play_id == play_id
    assert 0 <= state.position < 500
    await queue.stop()


@pytest.mark.parametrize("committed", [False, True])
async def test_music_queue_edit_supersedes_prefetch(queue, renderer, transcoder, committed):
    from kalinka_server.transcoder_proto import transcoder_pb2 as tp

    renderer.music_pcm = 1
    renderer.announce_capabilities(renderer.capabilities)
    await queue.add(_tracks("dsd-a", "dsd-b", "dsd-c"))
    await queue.play()
    await settled()
    play_id = (await queue.get_playback_state()).play_id
    (first,) = transcoder.streams
    after, revision, occurrence, source = first.offers[0]
    assert source.uri.endswith("dsd-b")
    if committed:
        first.boundaries.put_nowait(
            tp.Boundary(
                after=after,
                revision=revision,
                occurrence=occurrence,
                frame=17640000,
                input_frame=35280000,
                duration_ms=200000,
            )
        )
        await settled()
    await queue.move(2, 1)
    await settled()
    current = transcoder.streams[-1]
    assert (first is not current) == committed
    assert first.closed == committed
    assert first.playback.session == current.playback.session
    if not committed:
        assert current.offers[-1][1] > revision
    assert current.offers[-1][-1].uri.endswith("dsd-c")
    assert (await queue.get_playback_state()).play_id == play_id
    assert not renderer.queued
    await queue.stop()


async def test_music_one_report_crosses_duplicate_occurrences(queue, renderer, transcoder):
    from kalinka_server.renderer_proto import renderer_pb2 as rp
    from kalinka_server.transcoder_proto import transcoder_pb2 as tp

    renderer.music_pcm = 1
    renderer.announce_capabilities(renderer.capabilities)
    a, b = _tracks("dsd-a", "dsd-b")
    await queue.add([a, b, b])
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    ids = set()
    for frame in (1, 2):
        after, revision, occurrence, source = stream.offers[-1]
        assert source.uri.endswith("dsd-b")
        assert occurrence not in ids
        ids.add(occurrence)
        stream.boundaries.put_nowait(
            tp.Boundary(
                after=after,
                revision=revision,
                occurrence=occurrence,
                frame=frame,
                input_frame=frame * 2,
                duration_ms=1000,
            )
        )
        await settled()
    assert stream.offers[-1][-1] is None
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, renderer.current, 3)
    await settled()
    assert (await queue.get_playback_state()).index == 2
    assert len(sent(renderer)) == 1
    await queue.stop()


async def test_music_lookahead_holds_the_producer_until_playout(
    queue, renderer, transcoder, monkeypatch
):
    from kalinka_server import music_run
    from kalinka_server.renderer_proto import renderer_pb2 as rp
    from kalinka_server.transcoder_proto import transcoder_pb2 as tp

    monkeypatch.setattr(music_run, "_WINDOW", 1)
    renderer.music_pcm = 1
    renderer.announce_capabilities(renderer.capabilities)
    await queue.add(_tracks("dsd-a", "dsd-b", "dsd-c"))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    after, revision, occurrence, _ = stream.offers[0]
    stream.boundaries.put_nowait(
        tp.Boundary(
            after=after, revision=revision, occurrence=occurrence, frame=10000, input_frame=20001
        )
    )
    await settled()
    assert stream.paused and len(stream.offers) == 1
    await queue.pause(True)
    await settled()
    await queue.pause(False)
    await settled()
    assert stream.paused
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, renderer.current, 10000)
    await settled()
    assert not stream.paused
    assert stream.offers[-1][-1].uri.endswith("dsd-c")
    await queue.stop()


async def test_music_seek_fences_the_old_finish_before_dispatch(queue, renderer, transcoder):
    from kalinka_server.renderer_proto import renderer_pb2 as rp

    renderer.music_pcm = 1
    renderer.announce_capabilities(renderer.capabilities)
    await queue.add(_tracks("dsd-a", "dsd-b"))
    await queue.play()
    await settled()
    play_id = (await queue.get_playback_state()).play_id
    token = renderer.current
    player = queue._track_player
    player.seek(90000)
    assert player.get_state().position == 90000
    renderer._emit_state(rp.PLAYBACK_STATE_FINISHED, token)
    await settled()
    state = await queue.get_playback_state()
    assert state.index == 0 and state.play_id == play_id
    assert 90000 <= state.position < 91000
    assert transcoder.opened[-1][0].uri.endswith("dsd-a")
    await queue.stop()


def _music_renderer(renderer):
    renderer.music_pcm = 1
    renderer.announce_capabilities(renderer.capabilities)


def _commit(stream, frame=10000, **values):
    from kalinka_server.transcoder_proto import transcoder_pb2 as tp

    after, revision, occurrence, _ = stream.offers[-1]
    stream.boundaries.put_nowait(
        tp.Boundary(
            after=after, revision=revision, occurrence=occurrence, frame=frame, **values
        )
    )


async def test_manual_pick_retires_the_run_even_if_it_crosses_while_opening(
    queue, renderer, slow_start, transcoder
):
    from kalinka_server.renderer_proto import renderer_pb2 as rp

    _music_renderer(renderer)
    opening, release = slow_start
    opening.set()
    await queue.add(_tracks("a", "b", "c", "picked"))
    await queue.play()
    await settled()
    (run,) = transcoder.streams
    token = renderer.current
    for frame in (10000, 20000):
        _commit(run, frame=frame, input_frame=20001)
        await settled()
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, token, 10000)
    await settled()
    assert queue.current_track_id == 1
    opening.clear()
    await queue.play(3)
    await asyncio.wait_for(opening.wait(), 1)
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, token, 20000)
    await settled()
    pending = await queue.get_playback_state()
    assert pending.state is PlayerStateEnum.BUFFERING
    release.set()
    await settled()
    assert run.closed
    assert renderer.current != token and not renderer.queued
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING
    assert state.index == 3 and state.play_id == pending.play_id


async def test_seek_during_open_replaces_the_pending_selection(
    queue, renderer, slow_start, transcoder
):
    _music_renderer(renderer)
    opening, _ = slow_start
    opening.set()
    await queue.add(_tracks("a", "b"))
    await queue.play()
    await settled()
    opening.clear()
    await queue.play(1)
    await asyncio.wait_for(opening.wait(), 1)
    await queue.seek(120000)
    await settled()
    state = await queue.get_playback_state()
    assert state.state is PlayerStateEnum.PLAYING
    assert state.index == 1 and 120000 <= state.position < 121000
    assert transcoder.opened[-1][0].start_offset_ms == 120000
    assert not renderer.queued


async def test_music_edit_while_old_choice_commits(queue, renderer, transcoder):
    _music_renderer(renderer)
    tracks = _tracks("dsd-a", "dsd-b", "dsd-c")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed():
        entered.set()
        await release.wait()
        return await _source(tracks[2].id)

    queue._sources.serve(tracks[2].id, delayed)
    await queue.add(tracks)
    await queue.play()
    await settled()
    (old,) = transcoder.streams
    play_id = (await queue.get_playback_state()).play_id
    await queue.move(2, 1)
    await asyncio.wait_for(entered.wait(), 1)
    assert old.paused
    _commit(old, input_frame=20001)
    await settled()
    assert old.closed and len(transcoder.streams) == 2
    assert (await queue.get_playback_state()).play_id == play_id
    release.set()
    await settled()
    assert transcoder.streams[-1].offers[-1][-1].uri.endswith("dsd-c")
    assert not renderer.queued
    await queue.stop()


async def test_music_uncommitted_end_can_be_replaced_in_place(queue, renderer, transcoder):
    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a"))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    assert stream.offers[-1][-1] is None
    await queue.add(_tracks("dsd-b"))
    await settled()
    assert stream.offers[-1][-1].uri.endswith("dsd-b")
    assert not stream.paused
    assert not stream.closed
    await queue.play_next(1)
    await settled()
    assert not renderer.queued
    assert len(transcoder.streams) == 1
    await queue.stop()


@pytest.mark.parametrize("replace_with", ["stop", "seek", "next", "pause", "disconnect"])
async def test_music_seek_supersedes_blocked_replacement(
    queue, renderer, transcoder, replace_with
):
    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a", "dsd-b"))
    await queue.play()
    await settled()
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    begin = transcoder.begin

    async def delayed(source, output, **kwargs):
        if source.start_offset_ms == 90000:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return await begin(source, output, **kwargs)

    transcoder.begin = delayed
    play_id = (await queue.get_playback_state()).play_id
    await queue.seek(90000)
    await asyncio.wait_for(entered.wait(), 1)
    pending = await queue.get_playback_state()
    assert (pending.play_id, pending.position, pending.stream_url) == (play_id, 90000, None)
    if replace_with == "seek":
        await queue.seek(12000)
        await queue.seek(65000)
    elif replace_with == "next":
        await queue.next()
    elif replace_with == "pause":
        await queue.pause(True)
        await queue.seek(12000)
        await queue.seek(65000)
    elif replace_with == "disconnect":
        renderer.drop_link()
        await queue.seek(65000)
    else:
        await queue.stop()
    await asyncio.wait_for(cancelled.wait(), 1)
    await settled()
    state = await queue.get_playback_state()
    if replace_with in ("pause", "disconnect"):
        assert (state.position, state.play_id) == (65000, play_id)
        assert "set_source" not in operations(renderer)
        if replace_with == "pause":
            assert state.state is PlayerStateEnum.PAUSED
            await queue.pause(False)
        else:
            assert state.state is PlayerStateEnum.BUFFERING
            await renderer.relink()
        await settled()
        state = await queue.get_playback_state()
        assert state.state is PlayerStateEnum.PLAYING
        assert operations(renderer).count("set_source") == 1
    if replace_with in ("seek", "pause", "disconnect"):
        assert 65000 <= state.position < 66000
        assert state.play_id == play_id and state.index == 0
    elif replace_with == "next":
        assert state.index == 1 and state.play_id != play_id
        assert transcoder.opened[-1][0].uri.endswith("dsd-b")
    else:
        assert state.state is PlayerStateEnum.STOPPED
        assert all(s.closed for s in transcoder.streams)
    await queue.stop()


async def test_music_renderer_events_use_logical_play_id(queue, renderer, transcoder, emitter):
    from kalinka_plugin_sdk.events import PlaybackEventReport
    from kalinka_server.playback_events import PlaybackEventRelay
    from kalinka_server.renderer_proto import renderer_pb2 as rp
    from tests.sim_renderer import clipping

    _music_renderer(renderer)
    PlaybackEventRelay(renderer.registry, renderer.pool, emitter.dispatch)
    await queue.add(_tracks("dsd-a", "dsd-b"))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    _commit(stream, input_frame=20001, last_start_offset_ms=199999)
    await settled()
    token = renderer.current
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, token, 10000)
    await settled()
    play_id = (await queue.get_playback_state()).play_id
    renderer.report_event(clipping(1, token))
    await queue.seek(30000)
    await settled()
    renderer.report_event(clipping(2, token))
    renderer.report_event(clipping(3, renderer.current))
    reports = [
        call.args[0] for call in emitter.dispatch.call_args_list
        if isinstance(call.args[0], PlaybackEventReport)
    ]
    assert [event.play_id for event in reports] == [play_id, play_id]
    assert [event.details["clipped_samples"] for event in reports] == [1, 3]
    await queue.stop()


async def test_music_final_boundary_after_finished_is_adopted_once(
    queue, renderer, transcoder, emitter
):
    from kalinka_plugin_sdk.events import PlaybackStateChangedEvent

    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a", "dsd-b"))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    renderer.finish_current()
    await settled()
    assert (await queue.get_playback_state()).index == 0
    _commit(stream, input_frame=20001)
    await settled()
    _commit(stream, frame=20000)
    await settled()
    assert len(sent(renderer)) == 1
    assert (await queue.get_playback_state()).index == 1
    states = [
        call.args[0].state for call in emitter.dispatch.call_args_list
        if isinstance(call.args[0], PlaybackStateChangedEvent)
    ]
    assert [s.index for s in states if s.state is PlayerStateEnum.PLAYING] == [0, 1]
    await queue.stop()


async def test_a_setting_while_music_awaits_its_final_boundary_lets_it_move_on(
    queue, renderer, transcoder
):
    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a", "dsd-b"))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    renderer.finish_current()
    await settled()

    renderer.rebuild()
    await settled()
    _commit(stream, input_frame=20001)
    await settled()
    _commit(stream, frame=20000)
    await settled()

    assert not stream.closed
    assert (await queue.get_playback_state()).index == 1


async def test_music_tiny_tracks_do_not_block_renderer_startup(
    queue, renderer, transcoder, monkeypatch
):
    from kalinka_server import music_run

    monkeypatch.setattr(music_run, "_WINDOW", 2)
    monkeypatch.setattr(music_run, "_MAX_FUTURE", 4)
    _music_renderer(renderer)
    await queue.add(_tracks(*[f"dsd-{i}" for i in range(6)]))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    for frame in range(1, 5):
        assert stream.offers[-1][-1].uri.endswith(f"dsd-{frame}")
        _commit(stream, frame=frame, input_frame=frame * 2)
        await settled()
    assert stream.offers[-1][-1] is None
    assert not getattr(stream, "paused", False)
    await queue.stop()


async def test_music_reconnect_after_final_completion(queue, renderer, transcoder):
    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a", "flac"))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    _commit(stream)
    await settled()
    renderer.drop_link()
    renderer.finish_current()
    await renderer.relink()
    await settled()
    assert (await queue.get_playback_state()).index == 1
    assert sent(renderer)[-1].uri == "http://h/flac"
    await queue.stop()


async def test_music_seek_before_a_direct_handoff_drops_only_the_old_prefetch(
    queue, renderer, transcoder
):
    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a", "flac"))
    await queue.play()
    await settled()
    await queue.play_next(1)
    await settled()
    (previous,) = renderer.queued
    await queue.seek(198000)
    await settled()
    assert len(transcoder.streams) == 2
    assert len(renderer.queued) == 1 and renderer.queued[0] != previous
    renderer.finish_current()
    await settled()
    state = await queue.get_playback_state()
    assert state.index == 1 and state.stream_url == "http://h/flac"
    await queue.stop()


@pytest.mark.parametrize("mode", [TranscodeMode.automatic, TranscodeMode.disabled])
async def test_smb_passthrough_seeks_on_the_renderer(queue, renderer, transcoder, modes, mode):
    _music_renderer(renderer)
    modes[renderer.RENDERER_ID] = mode
    await queue.add(_tracks("shared"))
    await queue.play()
    await settled()
    start = await queue.get_playback_state()
    assert start.stream_url is None and start.transcoded is None
    assert sent(renderer)[0].mime_type == "audio/flac"
    await queue.seek(90000)
    await settled()
    assert operations(renderer)[-1] == "seek"
    assert renderer.commands[-1].seek.position_ms == 90000
    assert (await queue.get_playback_state()).play_id == start.play_id
    ((source, output),) = transcoder.opened
    assert source.uri == "smb://nas/m/a.flac" and output is None
    assert transcoder.streams[0].playback is None
    await queue.stop()
    await settled()
    assert transcoder.streams[0].closed


async def test_music_automatic_keeps_compatible_flac_after_share_on_seek(queue, renderer, transcoder):
    from kalinka_server.renderer_proto import renderer_pb2 as rp

    _music_renderer(renderer)
    record = renderer.registry.get(renderer.RENDERER_ID)
    record.capabilities = replace(record.capabilities, output_rates=(44100,))
    await queue.add(_tracks("shared-hires", "flac", "flac-next"))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    assert stream.offers[0][-1].uri.endswith("/flac")
    _commit(stream, input_frame=10000, duration_ms=200000, last_start_offset_ms=199999)
    await settled()
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, renderer.current, 10000)
    await settled()
    second = await queue.get_playback_state()
    assert second.index == 1
    await queue.seek(90000)
    await settled()
    assert (await queue.get_playback_state()).play_id == second.play_id
    assert transcoder.opened[-1][0].uri.endswith("/flac")
    assert transcoder.streams[-1].offers[0][-1].uri.endswith("/flac-next")
    assert not renderer.queued
    await queue.stop()


@pytest.mark.parametrize("kind, expected", [("native", {176400: 8192}), ("web", {})])
async def test_music_only_native_runs_request_local_filter_history(
    queue, renderer, transcoder, kind, expected
):
    renderer.music_history_by_rate = ((176400, 8192),)
    _music_renderer(renderer)
    renderer.registry.get(renderer.RENDERER_ID).kind = kind
    await queue.add(_tracks("dsd"))
    await queue.play()
    await settled()
    assert transcoder.streams[0].playback.history_by_rate == expected
    await queue.seek(12000)
    await settled()
    assert transcoder.streams[1].playback.history_by_rate == expected
    assert transcoder.opened[-1][0].start_offset_ms == 12000
    await queue.stop()


async def test_replacement_obeys_the_latest_renderer_capabilities(renderer, transcoded):
    from kalinka_server.music_run import Item, MusicRun
    from kalinka_server.source_routes import SourceRoutes

    routes = SourceRoutes(renderer.registry, transcoded=transcoded)
    routes.successor = Mock()
    source = await _source(_tracks("dsd-a")[0].id)
    run = MusicRun(Item(1, source), 12000, 2, 3)
    delivery = await routes.deliver(source, renderer.RENDERER_ID, 12000, 1, run)
    assert delivery.transcoded.music is None
    assert delivery.mime_type == "audio/flac"
    assert "epoch=" not in delivery.uri
    delivery.release()
    await transcoded.close()


@pytest.mark.parametrize("edit", ["remove", "insert", "move"])
@pytest.mark.parametrize("committed", [False, True])
async def test_edit_inside_queued_run(queue, renderer, transcoder, edit, committed):
    from kalinka_server.renderer_proto import renderer_pb2 as rp

    _music_renderer(renderer)
    await queue.add(_tracks("flac", "dsd-b", "dsd-c", "dsd-d"))
    await queue.play()
    await settled()
    await queue.play_next(1)
    await settled()
    (first,) = transcoder.streams
    assert first.offers[-1][-1].uri.endswith("dsd-c")
    if committed:
        _commit(first, input_frame=20001, duration_ms=200000)
        await settled()
    if edit == "remove":
        await queue.remove([2])
    elif edit == "insert":
        await queue.add(_tracks("dsd-new"), index=2)
    else:
        await queue.move(3, 2)
    await settled()
    current = transcoder.streams[-1]
    assert first.closed == committed
    assert current.offers[-1][-1].uri.endswith("dsd-new" if edit == "insert" else "dsd-d")
    assert len(renderer.queued) == 1
    renderer.finish_current()
    await settled()
    _commit(current, input_frame=20001, duration_ms=200000)
    await settled()
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, renderer.current, 10010)
    await settled()
    assert (await queue.get_playback_state()).index == 2
    assert queue.current_stream_id == queue._track_player.get_state().stream_id
    await queue.stop()


async def test_direct_seek_replaces_queued_music_reader(queue, renderer, transcoder):
    _music_renderer(renderer)
    await queue.add(_tracks("flac", "dsd-b"))
    await queue.play()
    await settled()
    await queue.play_next(1)
    await settled()
    (first,) = transcoder.streams
    await queue.seek(100)
    await settled()
    assert first.closed and len(renderer.queued) == 1
    assert transcoder.streams[-1].playback.generation != first.playback.generation
    assert transcoder.opened[-1][0].start_offset_ms == 0
    renderer.finish_current()
    await settled()
    assert (await queue.get_playback_state()).index == 1
    await queue.stop()


@pytest.mark.parametrize("limit, duration, expected", [
    (299999, None, 120000), (59999, 300000, 59899), (None, 300000, None),
])
async def test_joined_seek_uses_decoder_limit(queue, renderer, transcoder, limit, duration, expected):
    from kalinka_server.renderer_proto import renderer_pb2 as rp

    _music_renderer(renderer)
    await queue.add(_tracks("dsd-a", "dsd-b"))
    await queue.play()
    await settled()
    (stream,) = transcoder.streams
    stream.last_start_offset_ms = 29999
    _commit(stream, input_frame=20001, duration_ms=duration, last_start_offset_ms=limit)
    await settled()
    renderer._emit_state(rp.PLAYBACK_STATE_PLAYING, renderer.current, 10010)
    await settled()
    await queue.seek(120000)
    await settled()
    if expected is None:
        assert not stream.closed and len(transcoder.streams) == 1
    else:
        assert stream.closed and transcoder.opened[-1][0].start_offset_ms == expected
    await queue.stop()


async def test_stop_cancels_pending_share_discovery(queue, renderer, transcoded):
    from kalinka_plugin_sdk.inputmodule import ModuleAsset

    entered = asyncio.Event()
    cancelled = asyncio.Event()

    class Library:
        async def get_content_info(self, asset_id):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    async def source():
        return TrackSource(source=ModuleAsset(module="library", asset_id="file"), format="audio/flac")

    transcoded._module_for = lambda _: Library()
    (track,) = _tracks("flac")
    queue._sources.serve(track.id, source)
    await queue.add([track])
    await queue.play()
    await asyncio.wait_for(entered.wait(), 1)
    await queue.stop()
    await asyncio.wait_for(cancelled.wait(), 1)
    await settled()
    assert not sent(renderer)


@pytest.mark.parametrize("limit", [16, 256])
def test_seek_history_covers_frames_or_keeps_the_reader(monkeypatch, limit):
    from kalinka_plugin_sdk.transcoder import TranscodeSource
    from kalinka_server import music_run
    from kalinka_server.stream_state import AudioFormatInfo
    from tests.fake_transcoder import FakeStream

    monkeypatch.setattr(music_run, "_MAX_PREDECESSORS", limit)

    def item(i):
        uri = f"http://library/{i}"
        source = TrackSource(source=DirectUrl(url=uri), format="audio/flac")
        return music_run.Item(
            i, source, begin=i * 480, input_frame=i * 441,
            located=TranscodeSource(uri, "audio/flac"),
        )

    run = music_run.MusicRun(item(0), 0, 1, 1)
    run.stream = FakeStream(0)
    run.stream.source_format = AudioFormatInfo(44100, 2, 16)
    run._history_frames = 8192
    run.future.extend(item(i) for i in range(1, 21))
    assert len(list(run.advance(17 * 480))) == 17
    assert run.covers_seek(0) == (limit >= 17)
    assert len(run.replacement(30).descriptor.history) == min(limit, 17)
    assert run.covers_seek(30)
    assert len(list(run.advance(20 * 480))) == 3
    assert len(run.history) == min(limit, 19)
    monkeypatch.setattr(music_run, "_HISTORY_BYTES", 8)
    run.future.append(item(21))
    list(run.advance(21 * 480))
    assert not run.covers_seek(0)
    assert not run.history


async def test_queued_commit_during_revision_never_seeks_the_direct_track(queue, renderer, transcoder):
    from kalinka_server.transcoder_proto import transcoder_pb2 as tp

    _music_renderer(renderer)
    await queue.add(_tracks("flac", "dsd-b", "dsd-c", "dsd-d"))
    await queue.play()
    await settled()
    current = renderer.current
    await queue.play_next(1)
    await settled()
    (old,) = transcoder.streams
    after, revision, occurrence, _ = old.offers[-1]
    await queue.remove([2])
    await settled()
    assert old.offers[-1][-1].uri.endswith("dsd-d")
    old.boundaries.put_nowait(
        tp.Boundary(after=after, revision=revision, occurrence=occurrence, frame=10000, input_frame=20001)
    )
    await settled()
    assert old.closed and renderer.current == current
    assert "seek" not in operations(renderer)
    assert len(renderer.queued) == 1
    assert transcoder.streams[-1].offers[-1][-1].uri.endswith("dsd-d")
    await queue.stop()
