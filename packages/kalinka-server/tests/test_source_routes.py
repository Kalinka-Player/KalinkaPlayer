"""How each source reaches the renderer that is to play it."""

from types import SimpleNamespace

import pytest
from kalinka_plugin_sdk.direct_playback import OutputCapabilities
from kalinka_plugin_sdk.inputmodule import DirectUrl, ModuleAsset, SmbUrl, TrackSource
from kalinka_plugin_sdk.transcoder import TranscodeRefused
from kalinka_server.media_formats import MediaFormat, PlayableFormats
from kalinka_server.renderer_capabilities import RendererCapabilities
from kalinka_server.renderer_registry import RendererUnavailable
from kalinka_server.source_routes import Delivery, SourceRoutes
from kalinka_server.transcoded_sources import TranscodedSources
from kalinka_server.transcoding_settings import TranscodeMode, TranscodingSettings

from .fake_transcoder import FakeTranscoder

MP3 = TrackSource(source=DirectUrl(url="http://h/a.mp3"), format="audio/mpeg")
ASSET = TrackSource(source=ModuleAsset(module="m", asset_id="1"), format="audio/flac")
SHARED = TrackSource(source=SmbUrl(url="smb://nas/m/a.flac"), format="audio/flac")


def registry(server_addr=("10.0.0.1", 8000)):
    record = SimpleNamespace(
        friendly_name="Kitchen",
        server_addr=server_addr,
        capabilities=RendererCapabilities(
            OutputCapabilities(),
            formats=PlayableFormats((MediaFormat("audio/flac"),)),
        ),
    )
    return {"r": record}


async def test_what_the_renderer_plays_goes_out_as_it_is():
    delivery = await SourceRoutes(registry()).deliver(ASSET, "r", 1500)
    assert delivery.uri == "http://10.0.0.1:8000/content/m/1"
    assert (delivery.mime_type, delivery.start_offset_ms) == ("audio/flac", 1500)


async def test_a_transcoded_stream_starts_at_the_offset_itself():
    transcoder = FakeTranscoder()
    sources = TranscodedSources(transcoder, lambda _: TranscodingSettings(), {}.get)
    routes = SourceRoutes(registry(), transcoded=sources)

    assert routes.unplayable_reason(MP3, "r") is None
    delivery = await routes.deliver(MP3, "r", 1500)

    assert delivery.uri == delivery.transcoded.url
    assert delivery.start_offset_ms == 0
    ((source, _),) = transcoder.opened
    assert source.start_offset_ms == 1500


@pytest.mark.parametrize("mode", TranscodeMode)
async def test_each_renderers_own_settings_decide(mode):
    transcoder = FakeTranscoder()
    settings = {"r": TranscodingSettings(mode=mode)}
    sources = TranscodedSources(transcoder, settings.__getitem__, {}.get)
    routes = SourceRoutes(registry(), transcoded=sources)

    played = await routes.deliver(MP3, "r")
    assert bool(played.transcoded) is (mode is not TranscodeMode.disabled)
    playable = TrackSource(source=DirectUrl(url="http://h/a.flac"), format="flac")
    assert bool((await routes.deliver(playable, "r")).transcoded) is (
        mode is TranscodeMode.enabled
    )
    assert bool(routes.unplayable_reason(MP3, "r")) is (mode is TranscodeMode.disabled)


@pytest.mark.parametrize("fault", ["refusal", "unreadable"])
async def test_what_the_renderer_plays_does_not_depend_on_the_transcoder(fault):
    transcoder = FakeTranscoder()
    setattr(transcoder, fault, TranscodeRefused("unsupported", "mono and stereo only"))
    always = TranscodingSettings(mode=TranscodeMode.enabled)
    sources = TranscodedSources(transcoder, lambda _: always, {}.get)
    routes = SourceRoutes(registry(), transcoded=sources)
    playable = TrackSource(source=DirectUrl(url="http://h/a.flac"), format="flac")

    delivery = await routes.deliver(playable, "r", 1500)
    assert (delivery.uri, delivery.start_offset_ms) == ("http://h/a.flac", 1500)
    assert delivery.transcoded is None
    assert (await routes.deliver(MP3, "r")).transcoded is not None


async def test_without_a_transcoder_it_says_what_is_missing():
    routes = SourceRoutes(registry())
    assert "MP3" in routes.unplayable_reason(MP3, "r")
    assert "network share" in routes.unplayable_reason(SHARED, "r")
    assert routes.unplayable_reason(SHARED, None) is None
    with pytest.raises(RendererUnavailable):
        await routes.deliver(SHARED, "r")


async def test_a_renderer_without_our_address_gets_only_what_is_elsewhere():
    routes = SourceRoutes(registry(server_addr=None))
    assert (await routes.deliver(MP3, "r")).uri == "http://h/a.mp3"
    with pytest.raises(RendererUnavailable):
        await routes.deliver(ASSET, "r")


def test_a_delivery_is_released_once():
    released = []
    delivery = Delivery("http://h", "audio/flac", on_release=lambda: released.append(1))
    delivery.release()
    delivery.release()
    assert released == [1]
