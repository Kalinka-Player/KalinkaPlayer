"""What a queue or a collection keeps of a track's format: only one that is
the track's own, since a kept track outlives the setting that chose any
other."""

import pytest

from kalinka_eventbus.bus import EventBus
from kalinka_plugin_sdk.datamodel import (
    Album,
    EntityId,
    EntityType,
    PlaybackMode,
    PlaybackState,
    PlayerStateEnum,
    Track,
)
from kalinka_plugin_sdk.events import PlayQueueState
from kalinka_plugin_sdk.inputmodule import (
    DirectUrl,
    InputModule,
    ModuleCapability,
    TrackInfo,
    TrackSource,
)
from kalinka_plugin_sdk.track_format import FIELDS

from kalinka_server.config_model import KalinkaConfig
from kalinka_server.kept_format import as_kept, format_is_fixed
from kalinka_server.playqueue import PlayQueueImpl
from kalinka_server.renderer_registry import RendererRegistry
from kalinka_server.renderer_sessions import SessionPool
from kalinka_server.track_sources import ModuleTrackSources

FORMAT = {
    "mime_type": "audio/flac",
    "audio_codec": "flac",
    "sample_rate": 96000,
    "bits_per_sample": 24,
}
NO_FORMAT = dict.fromkeys(FORMAT)


def _track(source: str, local: str) -> Track:
    entity = EntityId(id=local, type=EntityType.TRACK, source=source)
    album = EntityId(id="album", type=EntityType.ALBUM, source=source)
    return Track(
        id=entity, title=local, duration=180, album=Album(id=album, title="album"), **FORMAT
    )


def _format(track: Track) -> dict:
    return track.model_dump(include=set(FIELDS))


class _Module(InputModule):
    def __init__(self, name: str, *capabilities: ModuleCapability):
        self._name = name
        self._capabilities = frozenset(capabilities)

    def module_name(self) -> str:
        return self._name

    def capabilities(self):
        return self._capabilities


MODULES = {
    "localfiles": _Module("localfiles", ModuleCapability.FIXED_TRACK_FORMAT),
    # A streaming service's format follows its quality setting.
    "qobuz": _Module("qobuz", ModuleCapability.CATALOGS),
}


def test_only_a_module_that_says_so_has_a_fixed_format():
    assert format_is_fixed(MODULES["localfiles"])
    assert not format_is_fixed(MODULES["qobuz"])
    assert not format_is_fixed(None)


def test_a_kept_track_keeps_its_format_only_where_it_is_its_own():
    asked = []

    def is_fixed(source):
        asked.append(source)
        return source == "localfiles"

    own, chosen, again = as_kept(
        [_track("localfiles", "l1"), _track("qobuz", "q1"), _track("qobuz", "q2")],
        is_fixed,
    )

    assert _format(own) == FORMAT
    assert _format(chosen) == _format(again) == NO_FORMAT
    assert (chosen.title, chosen.duration) == ("q1", 180)
    assert asked == ["localfiles", "qobuz"]


def test_a_source_is_asked_of_its_module_as_it_is_now():
    modules = dict(MODULES)
    sources = ModuleTrackSources(modules.get)

    assert sources.keeps_format("localfiles")
    assert not sources.keeps_format("qobuz")
    assert not sources.keeps_format("gone")
    modules["qobuz"] = _Module("qobuz", ModuleCapability.FIXED_TRACK_FORMAT)
    assert sources.keeps_format("qobuz")


@pytest.fixture
async def queue():
    registry = RendererRegistry(offline_timeout_s=30.0)
    pool = SessionPool(registry, "test-server-id")
    registry.set_on_removed(pool.handle_renderer_removed)
    bus = EventBus(
        initial_state=PlayQueueState(
            playback_state=PlaybackState(state=PlayerStateEnum.STOPPED),
            playback_mode=PlaybackMode(
                shuffle=False, repeat_single=False, repeat_all=False
            ),
            track_list=[],
        )
    )
    queue = PlayQueueImpl(
        KalinkaConfig(), bus, registry, pool, sources=ModuleTrackSources(MODULES.get)
    )
    yield queue
    await queue.__aexit__(None, None, None)
    bus.close()


async def _queued(queue) -> dict:
    return {track.id.id: _format(track) for track in (await queue.list(0, 10)).items}


async def test_the_queue_keeps_a_format_only_where_it_is_the_tracks_own(queue):
    await queue.add([_track("localfiles", "l1"), _track("qobuz", "q1")])

    assert await _queued(queue) == {"l1": FORMAT, "q1": NO_FORMAT}


async def test_a_track_a_plugin_hands_over_itself_is_kept_the_same_way(queue):
    async def source() -> TrackSource:
        return TrackSource(source=DirectUrl(url="https://qobuz.test/q1"), format="flac")

    handed = _track("qobuz", "q1")

    await queue.add(
        [TrackInfo(id=handed.id, source_retriever=source, metadata=handed)]
    )

    assert await _queued(queue) == {"q1": NO_FORMAT}


async def test_replacing_the_queue_keeps_formats_as_adding_does(queue):
    await queue.add([_track("qobuz", "q0")])

    await queue.replace([_track("qobuz", "q1"), _track("localfiles", "l1")])

    assert await _queued(queue) == {"q1": NO_FORMAT, "l1": FORMAT}
