"""Which container a source goes out in, decided per renderer at the append.

The same DASH track is a manifest to a renderer that plays DASH and an MP4
file, served here, to one that does not: the choice cannot be made when the
module hands the source over, only when it meets the renderer.
"""

import asyncio
from unittest.mock import Mock

import pytest
from kalinka_plugin_sdk import EventEmitter, TrackUnavailableEvent
from kalinka_plugin_sdk.datamodel import Album, EntityId, EntityType, Track
from kalinka_plugin_sdk.inputmodule import ModuleAsset, TrackSource
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.media_formats import MediaFormat, PlayableFormats
from kalinka_server.playqueue import PlayQueueImpl
from kalinka_server.renderer_registry import RendererRegistry
from kalinka_server.renderer_sessions import SessionPool
from kalinka_server.repackaged_sources import RepackagedSources

from tests.dash_store import DashStore
from tests.fake_track_sources import FakeTrackSources
from tests.sim_renderer import SimRenderer

DASH = "application/dash+xml"
BROWSER = PlayableFormats(
    (MediaFormat("audio/flac"), MediaFormat("audio/mp4", ("aac", "flac")))
)
NATIVE = PlayableFormats(
    (MediaFormat("audio/flac"), MediaFormat(DASH, ("aac", "flac")))
)


async def _dash(track_id: EntityId) -> TrackSource:
    return TrackSource(
        source=ModuleAsset(module="tidal", asset_id=f"dash-{track_id.id}"),
        format=DASH,
        audio_codec="flac",
    )


def _tracks(count: int) -> list[Track]:
    entities = [
        EntityId(id=str(n), type=EntityType.TRACK, source="tidal")
        for n in range(1, count + 1)
    ]
    return [
        Track(id=e, title=e.id, duration=10, album=Album(id=e, title="album"))
        for e in entities
    ]


@pytest.fixture
def renderer():
    registry = RendererRegistry(offline_timeout_s=30.0)
    pool = SessionPool(registry, "test-server-id")
    registry.set_on_removed(pool.handle_renderer_removed)
    sim = SimRenderer(registry, pool)
    sim.server_addr = ("10.0.0.1", 8000)
    return sim


@pytest.fixture
async def repackaged():
    registry = RepackagedSources(lambda _name: None, http=DashStore("16").client())
    yield registry
    await registry.close()


@pytest.fixture
def emitter():
    return Mock(spec=EventEmitter)


async def _queue(renderer, emitter, repackaged):
    queue = PlayQueueImpl(
        KalinkaConfig(),
        emitter,
        renderer.registry,
        renderer.pool,
        sources=FakeTrackSources(default=_dash),
        repackaged=repackaged,
    )
    await queue.__aenter__()
    return queue


def _sent(renderer):
    return [
        c.enqueue_source.source
        for c in renderer.commands
        if c.WhichOneof("op") == "enqueue_source"
    ]


def _route_id(source) -> str:
    return source.uri.rsplit("/", 1)[1]


async def test_a_renderer_without_dash_is_sent_the_track_as_an_mp4_file(
    renderer, emitter, repackaged
):
    renderer.formats = BROWSER
    renderer.connect()
    queue = await _queue(renderer, emitter, repackaged)
    await queue.add(_tracks(1))
    await queue.play()
    await asyncio.sleep(0.2)

    (source,) = _sent(renderer)
    assert source.uri.startswith("http://10.0.0.1:8000/repackaged/")
    assert source.mime_type == "audio/mp4"
    assert repackaged.find(_route_id(source)) is not None
    await queue.__aexit__(None, None, None)


async def test_a_renderer_that_plays_dash_is_sent_the_manifest(
    renderer, emitter, repackaged
):
    renderer.formats = NATIVE
    renderer.connect()
    queue = await _queue(renderer, emitter, repackaged)
    await queue.add(_tracks(1))
    await queue.play()
    await asyncio.sleep(0.2)

    (source,) = _sent(renderer)
    assert source.uri == "http://10.0.0.1:8000/content/tidal/dash-1"
    assert source.mime_type == DASH
    await queue.__aexit__(None, None, None)


async def test_a_renderer_that_lists_nothing_is_sent_the_manifest(
    renderer, emitter, repackaged
):
    renderer.connect()
    queue = await _queue(renderer, emitter, repackaged)
    await queue.add(_tracks(1))
    await queue.play()
    await asyncio.sleep(0.2)

    assert _sent(renderer)[0].mime_type == DASH
    await queue.__aexit__(None, None, None)


async def test_the_file_stops_being_served_when_its_stream_goes(
    renderer, emitter, repackaged
):
    renderer.formats = BROWSER
    renderer.connect()
    queue = await _queue(renderer, emitter, repackaged)
    await queue.add(_tracks(2))
    await queue.play()
    await asyncio.sleep(0.2)
    first = _route_id(_sent(renderer)[0])

    await queue.play(1)
    await asyncio.sleep(0.2)
    second = _route_id(_sent(renderer)[1])
    assert repackaged.find(first) is None
    assert repackaged.find(second) is not None

    await queue.stop()
    await asyncio.sleep(0.2)
    assert repackaged.find(second) is None
    await queue.__aexit__(None, None, None)


async def test_without_anything_to_repackage_it_the_track_is_passed_over(
    renderer, emitter
):
    renderer.formats = BROWSER
    renderer.connect()
    queue = await _queue(renderer, emitter, None)
    await queue.add(_tracks(1))
    await queue.play()
    await asyncio.sleep(0.2)

    assert _sent(renderer) == []
    assert [
        call.args[0].reason
        for call in emitter.dispatch.call_args_list
        if isinstance(call.args[0], TrackUnavailableEvent)
    ] == ["Sim Renderer cannot play MPEG-DASH"]
    await queue.__aexit__(None, None, None)
