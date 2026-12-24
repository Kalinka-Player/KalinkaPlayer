"""Tracks a renderer reads from the transcoder."""

import asyncio

import pytest
from kalinka_plugin_sdk.inputmodule import (
    ContentInfo,
    DirectUrl,
    ModuleAsset,
    SmbUrl,
    SourceUnavailableError,
    TrackSource,
)
from kalinka_plugin_sdk.transcoder import (
    DsdToPcm,
    SmbAccount,
    TranscodeRefused,
    TranscoderUnavailable,
)
from kalinka_server.config_model import (
    DsdFilter,
    DsdGain,
    DsdPcmRate,
    TranscodeFormat,
    TranscoderConfig,
    TranscodeRate,
)
from kalinka_server.stream_state import (
    AudioFormatInfo,
    AudioGraphNodeState,
    SignalPath,
    SignalStep,
    StreamError,
    StreamErrorSource,
    StreamInfo,
    StreamState,
)
from kalinka_server.transcoded_sources import TranscodedSources

from tests.fake_transcoder import FakeTranscoder

SERVER = ("10.0.0.1", 8000)
TRACK = TrackSource(source=DirectUrl(url="http://h/a.dsf?key=k"), format="audio/dsd")
FAILED = StreamState(
    state=AudioGraphNodeState.ERROR,
    error=StreamError(StreamErrorSource.HTTP_STREAM, "transfer closed"),
)


class Module:
    def __init__(self, info):
        self.info = info

    async def get_content_info(self, _asset_id):
        return self.info


@pytest.fixture
def transcoder():
    return FakeTranscoder()


@pytest.fixture
def settings():
    return TranscoderConfig()


@pytest.fixture
def modules():
    return {}


@pytest.fixture
async def sources(transcoder, settings, modules):
    sources = TranscodedSources(transcoder, lambda: settings, modules.get)
    yield sources
    await sources.close()


async def test_a_track_is_read_from_the_transcoder_itself(sources, transcoder):
    route = await sources.bind(TRACK, "audio/flac", SERVER, 1500)

    assert route.url == "http://10.0.0.1:8010/stream/0"
    ((source, output),) = transcoder.opened
    assert (source.uri, source.mime_type) == ("http://h/a.dsf?key=k", "audio/dsd")
    assert source.start_offset_ms == 1500
    assert output.media_type == "audio/flac"
    assert output.sample_rate_hz is None


async def test_an_ipv6_address_is_bracketed(sources):
    route = await sources.bind(TRACK, "audio/flac", ("fd00::1", 8000))
    assert route.url == "http://[fd00::1]:8010/stream/0"


async def test_the_stream_is_closed_with_the_route(sources, transcoder):
    route = await sources.bind(TRACK, "audio/flac", SERVER)
    await route.opened()
    sources.retire(route)
    sources.retire(route)
    await asyncio.sleep(0)
    assert transcoder.streams[0].closed


async def test_the_settings_hold_from_the_next_track(sources, transcoder, settings):
    settings.sample_rate = TranscodeRate.r48000
    settings.format = TranscodeFormat.wav
    settings.dsd_pcm_rate = DsdPcmRate.x2
    settings.dsd_filter = DsdFilter.wide
    settings.dsd_gain_db = DsdGain.full
    assert sources.preferred_format == "audio/wav"

    await sources.bind(TRACK, "audio/wav", SERVER)

    output = transcoder.opened[0][1]
    assert (output.media_type, output.sample_rate_hz) == ("audio/wav", 48000)
    assert output.dsd == DsdToPcm("2x", "wide", "6")


@pytest.mark.parametrize(
    "info, uri",
    [
        (ContentInfo(mime_type="a/b", local_path="/m/a #1.dsf"), "file:///m/a #1.dsf"),
        (
            ContentInfo(
                mime_type="a/b",
                reader=lambda: None,
                size=1,
                smb=SmbUrl(url="smb://nas/m/a.dsf", account=SmbAccount("me", "pw")),
            ),
            "smb://nas/m/a.dsf",
        ),
        (
            ContentInfo(mime_type="a/b", reader=lambda: None, size=1),
            "http://10.0.0.1:8000/content/mod/1",
        ),
    ],
)
async def test_a_modules_track_is_read_where_it_lies(
    sources, transcoder, modules, info, uri
):
    modules["mod"] = Module(info)
    track = TrackSource(
        source=ModuleAsset(module="mod", asset_id="1"), format="audio/dsd"
    )
    await sources.bind(track, "audio/flac", SERVER)
    source = transcoder.opened[0][0]
    assert source.uri == uri
    assert source.account == (info.smb.account if info.smb else None)


async def test_a_modules_manifest_is_read_through_the_server(sources, transcoder):
    track = TrackSource(
        source=ModuleAsset(module="tidal", asset_id="1"), format="application/dash+xml"
    )
    await sources.bind(track, "audio/flac", SERVER)
    assert transcoder.opened[0][0].uri == "http://10.0.0.1:8000/content/tidal/1"


@pytest.mark.parametrize(
    "error",
    [
        TranscodeRefused("busy", "Too many streams are open"),
        TranscoderUnavailable("the transcoder is gone"),
    ],
)
async def test_a_track_not_taken_in_fails_when_its_turn_comes(
    sources, transcoder, error
):
    transcoder.refusal = error
    route = await sources.bind(TRACK, "audio/flac", SERVER)
    assert route.url == "http://10.0.0.1:8010/stream/none"
    assert await route.opened() is None
    assert route.seen_from_track(FAILED).error.message == str(error)


@pytest.mark.parametrize("error", [SourceUnavailableError("asleep"), KeyError("x")])
async def test_a_plugin_that_fails_to_say_where_a_track_is_fails_that_track(
    sources, modules, error
):
    class Broken:
        async def get_content_info(self, _asset_id):
            raise error

    modules["mod"] = Broken()
    track = TrackSource(
        source=ModuleAsset(module="mod", asset_id="1"), format="audio/dsd"
    )
    route = await sources.bind(track, "audio/flac", SERVER)
    assert route.url.endswith("/stream/none")


async def test_a_track_that_does_not_open_says_why(sources, transcoder):
    transcoder.unreadable = TranscodeRefused("unreadable", "No such file")
    route = await sources.bind(TRACK, "audio/flac", SERVER)
    assert await route.opened() is None
    assert route.seen_from_track(FAILED).error.message == "No such file"
    assert route.seekable_position(5) == 5


async def test_a_stream_that_opens_as_the_route_goes_is_closed(sources, transcoder):
    answered = asyncio.Event()
    begin = transcoder.begin

    async def begin_slowly(source, output):
        stream = await begin(source, output)

        async def open_despite_cancellation():
            try:
                await answered.wait()
            except asyncio.CancelledError:
                pass
            return stream

        stream.opened = open_despite_cancellation
        return stream

    transcoder.begin = begin_slowly
    route = await sources.bind(TRACK, "audio/flac", SERVER)
    await asyncio.sleep(0.01)
    sources.retire(route)
    await asyncio.sleep(0.01)
    assert [stream.closed for stream in transcoder.streams] == [True]


async def test_a_route_retired_at_once_closes_its_stream(sources, transcoder):
    route = await sources.bind(TRACK, "audio/flac", SERVER)
    sources.retire(route)
    await asyncio.sleep(0.01)
    assert transcoder.streams[0].closed


async def test_a_seek_lands_where_a_stream_can_start(sources):
    route = await sources.bind(TRACK, "audio/flac", SERVER, 60_000)
    assert route.seekable_position(-5) == 0
    assert route.seekable_position(900_000) == 900_000
    await route.opened()
    assert route.seekable_position(900_000) == 199_899
    assert route.seekable_position(30_000) == 30_000


async def test_a_source_that_cannot_be_sought_has_nowhere_to_seek_to(
    sources, transcoder
):
    route = await sources.bind(TRACK, "audio/flac", SERVER)
    await route.opened()
    transcoder.streams[0].last_start_offset_ms = None
    assert route.seekable_position(30_000) is None


async def test_state_is_told_as_it_is_true_of_the_track(sources, transcoder):
    route = await sources.bind(TRACK, "audio/flac", SERVER, 60_000)
    await route.opened()
    state = StreamState(
        state=AudioGraphNodeState.STREAMING,
        position=1000,
        stream_info=StreamInfo(
            format=AudioFormatInfo(176400, 2, 24, "PCM24_LE"),
            signal_path=SignalPath([SignalStep("dither", "Dither")], 1.0),
        ),
    )

    seen = route.seen_from_track(state)

    assert seen.position == 61_000
    assert seen.stream_info.duration_ms == 260_000
    assert seen.stream_info.format.sample_format == "DSD"
    assert [s.kind for s in seen.stream_info.signal_path.steps] == [
        "dsd_to_pcm",
        "dither",
    ]
    assert seen.stream_info.signal_path.latency_ms == 1.3


async def test_an_error_names_what_went_wrong_in_the_transcoder(sources, transcoder):
    route = await sources.bind(TRACK, "audio/flac", SERVER)
    stream = await route.opened()
    assert route.seen_from_track(FAILED).error.message == "transfer closed"
    stream.failure = "The share went away"
    assert route.seen_from_track(FAILED).error.message == "The share went away"
