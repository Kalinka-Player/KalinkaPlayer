"""How each source reaches the renderer that is to play it."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from kalinka_plugin_sdk.direct_playback import OutputCapabilities
from kalinka_plugin_sdk.inputmodule import (
    ContentInfo, DirectUrl, DiscImage, ModuleAsset, SmbUrl, TrackSource,
)
from kalinka_plugin_sdk.transcoder import SmbAccount, TranscodeRefused
from kalinka_server.media_formats import MediaFormat, PlayableFormats
from kalinka_server.renderer_capabilities import RendererCapabilities
from kalinka_server.renderer_registry import RendererUnavailable
from kalinka_server.source_routes import Delivery, SourceRoutes
from kalinka_server.transcoded_sources import TranscodedSources
from kalinka_server.transcoding_settings import (
    TranscodeFormat, TranscodeMode, TranscodeRate, TranscodingSettings,
)

from .fake_transcoder import FakeTranscoder

MP3 = TrackSource(source=DirectUrl(url="http://h/a.mp3"), format="audio/mpeg")
ASSET = TrackSource(source=ModuleAsset(module="m", asset_id="1"), format="audio/flac")
SHARED = TrackSource(source=SmbUrl(url="smb://nas/m/a.flac"), format="audio/flac")


def registry(server_addr=("10.0.0.1", 8000)):
    record = SimpleNamespace(
        renderer_id="r",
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


@pytest.mark.parametrize("disc", [False, True])
async def test_library_passthrough_preserves_the_renderer_offset_and_image(disc):
    library = AsyncMock()
    share = SmbUrl(url="smb://nas/music/album.flac", account=SmbAccount("listener", "test"))
    library.get_content_info.return_value = ContentInfo(
        mime_type="audio/flac", reader=lambda: pytest.fail("Python read audio"), size=1000,
        smb=share,
    )
    transcoder = FakeTranscoder()
    sources = TranscodedSources(transcoder, lambda _: TranscodingSettings(), {"m": library}.get)
    outputs = registry()
    image = None
    if disc:
        image = DiscImage(
            asset=ModuleAsset(module="m", asset_id="image"), format="audio/flac",
            start_frame=4410, end_frame=441000, sample_rate_hz=44100,
        )
        outputs["r"].capabilities = replace(
            outputs["r"].capabilities,
            formats=PlayableFormats((MediaFormat("audio/flac", frame_ranges=True),)),
        )
    routes = SourceRoutes(outputs, transcoded=sources)
    track = ASSET.model_copy(update={"disc_image": image})
    delivery = await routes.deliver(track, "r", 1500)
    library.get_content_info.assert_awaited_once_with("image" if disc else "1")
    assert delivery.passthrough and delivery.transcoded is None
    assert delivery.uri == "http://10.0.0.1:8010/stream/0"
    assert delivery.start_offset_ms == 1500 and delivery.image == image
    ((source, output),) = transcoder.opened
    assert source.uri == share.url and source.account == share.account
    assert source.frame_range is None and source.start_offset_ms == 0
    assert output is None
    await asyncio.sleep(0)
    delivery.release()
    await asyncio.sleep(0)
    assert transcoder.streams[0].closed
    transcoder.refusal = TranscodeRefused("busy", "No free slot")
    busy = await routes.deliver(track, "r")
    assert "/content/m/" in busy.uri and busy.image == image
    transcoder.become(False)
    fallback = await routes.deliver(track, "r")
    assert "/content/m/" in fallback.uri
    assert fallback.image == image
    await sources.close()


@pytest.mark.parametrize("ranges, rate, converted", [
    (True, TranscodeRate.output, False),
    (True, TranscodeRate.source, False),
    (True, TranscodeRate.r44100, False),
    (True, TranscodeRate.match_output, True),
    (True, TranscodeRate.r48000, True),
    (False, TranscodeRate.output, True),
])
async def test_flac_cue_track_with_a_wav_fallback(ranges, rate, converted):
    image = DiscImage(
        asset=ModuleAsset(module="m", asset_id="album"), format="audio/flac",
        audio_codec="flac", start_frame=44100, end_frame=441000, sample_rate_hz=44100,
    )
    track = TrackSource(
        source=ASSET.source, format="audio/wav", audio_codec="pcm", disc_image=image,
    )
    outputs = registry()
    outputs["r"].capabilities = replace(
        outputs["r"].capabilities, output_rates=(48000,),
        formats=PlayableFormats((MediaFormat("audio/flac", frame_ranges=ranges), MediaFormat("audio/wav"))),
    )
    settings = TranscodingSettings(
        mode=TranscodeMode.enabled, format=TranscodeFormat.flac, sample_rate=rate,
    )
    library = AsyncMock()
    library.get_content_info.return_value = ContentInfo(
        mime_type="audio/flac", smb=SmbUrl(url="smb://nas/music/album.flac"),
    )
    transcoder = FakeTranscoder()
    sources = TranscodedSources(transcoder, lambda _: settings, {"m": library}.get)
    routes = SourceRoutes(outputs, transcoded=sources)
    try:
        delivery = await routes.deliver(track, "r", 1500)
        ((source, output),) = transcoder.opened
        assert source.uri == "smb://nas/music/album.flac"
        assert delivery.mime_type == "audio/flac"
        if converted:
            assert delivery.transcoded and delivery.image is None
            assert source.frame_range == (44100, 441000, 44100)
            assert source.start_offset_ms == 1500
            assert output.sample_rate_hz == (48000 if ranges else None)
        else:
            assert delivery.passthrough and delivery.transcoded is None
            assert output is None and source.frame_range is None
            assert delivery.image == image and delivery.start_offset_ms == 1500
        assert not routes.outdated(delivery, "r")
        settings = replace(settings, sample_rate=TranscodeRate.match_output)
        assert routes.outdated(delivery, "r") == (rate not in (TranscodeRate.match_output, TranscodeRate.r48000))
        delivery.release()
    finally:
        await sources.close()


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
