"""Tracks a renderer reads from the transcoder."""

import asyncio

import pytest
from kalinka_plugin_sdk.inputmodule import (
    ContentInfo,
    DirectUrl,
    DiscImage,
    ModuleAsset,
    SmbUrl,
    SourceUnavailableError,
    TrackSource,
)
from kalinka_plugin_sdk.transcoder import (
    DsdToPcm,
    SmbAccount,
    TranscodeOutput,
    TranscodeRefused,
    TranscoderUnavailable,
)
from kalinka_server.media_formats import FLAC, MUSIC_PCM, OGG, WAV
from kalinka_server.stream_state import (
    AudioFormatInfo,
    AudioGraphNodeState,
    DeviceAccess,
    DeviceInfo,
    SignalPath,
    SignalStep,
    StreamError,
    StreamErrorSource,
    StreamInfo,
    StreamState,
)
from kalinka_server.transcoded_sources import TranscodedSources
from kalinka_server.transcoding_settings import TranscodingSettings

from tests.fake_transcoder import FakeTranscoder

TO_FLAC = TranscodeOutput()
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
def modules():
    return {}


@pytest.fixture
async def sources(transcoder, modules):
    sources = TranscodedSources(
        transcoder, lambda _: TranscodingSettings(), modules.get
    )
    yield sources
    await sources.close()


async def test_a_track_is_read_from_the_transcoder_itself(sources, transcoder):
    route = await sources.bind(TRACK, TO_FLAC, SERVER, 1500)

    assert route.url == "http://10.0.0.1:8010/stream/0"
    ((source, output),) = transcoder.opened
    assert (source.uri, source.mime_type) == ("http://h/a.dsf?key=k", "audio/dsd")
    assert source.start_offset_ms == 1500
    assert output == TO_FLAC


async def test_an_ipv6_address_is_bracketed(sources):
    route = await sources.bind(TRACK, TO_FLAC, ("fd00::1", 8000))
    assert route.url == "http://[fd00::1]:8010/stream/0"


async def test_the_stream_is_closed_with_the_route(sources, transcoder):
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
    await route.opened()
    sources.retire(route)
    sources.retire(route)
    await asyncio.sleep(0)
    assert transcoder.streams[0].closed


async def test_a_discs_track_is_read_from_the_disc(sources, transcoder, modules):
    modules["mod"] = Module(ContentInfo(mime_type="a/b", local_path="/m/disc.flac"))
    track = TrackSource(
        source=ModuleAsset(module="mod", asset_id="cut"),
        format="audio/wav",
        audio_codec="pcm",
        disc_image=DiscImage(
            asset=ModuleAsset(module="mod", asset_id="disc"),
            format="audio/flac",
            audio_codec="flac",
            start_frame=1000,
            end_frame=9000,
            sample_rate_hz=44100,
        ),
    )
    await sources.bind(track, TO_FLAC, SERVER, 50)
    source = transcoder.opened[0][0]
    assert (source.uri, source.mime_type) == ("file:///m/disc.flac", "audio/flac")
    assert source.frame_range == (1000, 9000, 44100)
    assert source.start_offset_ms == 50


async def test_it_is_converted_to_what_was_asked_for(sources, transcoder):
    wanted = TranscodeOutput("audio/ogg", dsd=DsdToPcm("2x"), max_sample_rate_hz=48000)
    await sources.bind(TRACK, wanted, SERVER)
    assert transcoder.opened[0][1] == wanted


def test_whoever_asked_hears_of_the_transcoder_and_of_the_settings(sources, transcoder):
    heard = []
    sources.on_changed(lambda: heard.append(1))
    transcoder.become(False)
    sources.settings_changed("rid")
    assert heard == [1, 1]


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
    await sources.bind(track, TO_FLAC, SERVER)
    source = transcoder.opened[0][0]
    assert source.uri == uri
    assert source.account == (info.smb.account if info.smb else None)


async def test_a_modules_manifest_is_read_through_the_server(sources, transcoder):
    track = TrackSource(
        source=ModuleAsset(module="tidal", asset_id="1"), format="application/dash+xml"
    )
    await sources.bind(track, TO_FLAC, SERVER)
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
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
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
    route = await sources.bind(track, TO_FLAC, SERVER)
    assert route.url.endswith("/stream/none")


async def test_a_track_that_does_not_open_says_why(sources, transcoder):
    transcoder.unreadable = TranscodeRefused("unreadable", "No such file")
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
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
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
    await asyncio.sleep(0.01)
    sources.retire(route)
    await asyncio.sleep(0.01)
    assert [stream.closed for stream in transcoder.streams] == [True]


async def test_a_route_retired_at_once_closes_its_stream(sources, transcoder):
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
    sources.retire(route)
    await asyncio.sleep(0.01)
    assert transcoder.streams[0].closed


async def test_a_seek_lands_where_a_stream_can_start(sources):
    route = await sources.bind(TRACK, TO_FLAC, SERVER, 60_000)
    assert route.seekable_position(-5) == 0
    assert route.seekable_position(900_000) == 900_000
    await route.opened()
    assert route.seekable_position(900_000) == 199_899
    assert route.seekable_position(30_000) == 30_000


async def test_a_source_that_cannot_be_sought_has_nowhere_to_seek_to(
    sources, transcoder
):
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
    await route.opened()
    transcoder.streams[0].last_start_offset_ms = None
    assert route.seekable_position(30_000) is None


async def test_state_is_told_as_it_is_true_of_the_track(sources, transcoder):
    route = await sources.bind(TRACK, TO_FLAC, SERVER, 60_000)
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


async def test_renderer_decode_separates_the_sent_flac_from_renderer_dsp(sources):
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
    stream = await route.opened()
    stream.source_format = AudioFormatInfo(96000, 2, 24, "PCM24_LE")
    stream.signal_path = SignalPath(
        [_step("resample", False), _step("encode", True), _step("sent", True)], 0.7
    )
    decoded = AudioFormatInfo(192000, 2, 24, "PCM24_LE")
    renderer = StreamInfo(
        format=decoded,
        device=DeviceInfo(decoded, DeviceAccess.EXCLUSIVE),
        signal_path=SignalPath([_step("float", True), _step("integer", True)], 0.5),
    )
    state = StreamState(state=AudioGraphNodeState.STREAMING, stream_info=renderer)

    for _ in range(2):
        info = route.seen_from_track(state).stream_info
        assert info.format == stream.source_format
        assert info.as_received is renderer
        assert not info.lossless_path
        assert info.signal_path.latency_ms == 1.2
        steps = info.signal_path.steps
        assert [s.kind for s in steps] == [
            "resample", "encode", "sent", "decode", "float", "integer"
        ]
        assert steps[2].name == "Sent to renderer"
        assert steps[3] == SignalStep(
            "decode", "Decoded by renderer", "FLAC to PCM · 192 kHz · 24-bit · Stereo", True
        )
    assert stream.signal_path.steps[-1].name == "sent"
    assert renderer.signal_path.steps[0].kind == "float"


@pytest.mark.parametrize(
    "transport, decoded, summary, lossless",
    [
        (
            FLAC,
            AudioFormatInfo(44100, 1, 16, "PCM16_LE"),
            "FLAC to PCM · 44.1 kHz · 16-bit · Mono",
            True,
        ),
        (
            OGG,
            AudioFormatInfo(48000, 2, 32, "PCM_FLOAT32_LE"),
            "Ogg Vorbis to PCM · 48 kHz · 32-bit float · Stereo",
            False,
        ),
        (OGG, AudioFormatInfo(), "Ogg Vorbis to PCM", False),
        (MUSIC_PCM, AudioFormatInfo(48000, 2, 16, "PCM16_LE"), None, True),
        (WAV, AudioFormatInfo(48000, 2, 16, "PCM16_LE"), None, True),
    ],
)
async def test_only_coded_transports_need_a_second_decode(
    sources, transport, decoded, summary, lossless
):
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
    stream = await route.opened()
    stream.media_type = transport
    stream.signal_path = SignalPath([_step("sent", True)])
    received = StreamInfo(format=decoded, device=DeviceInfo(decoded, DeviceAccess.EXCLUSIVE))
    state = StreamState(state=AudioGraphNodeState.STREAMING, stream_info=received)
    info = route.seen_from_track(state).stream_info
    assert info.lossless_path is lossless
    steps = info.signal_path.steps
    if summary is None:
        assert [s.kind for s in steps] == ["sent"]
    else:
        assert steps[1:] == [SignalStep("decode", "Decoded by renderer", summary, lossless)]
        received.signal_path = SignalPath([_step("decode", lossless)])
        steps = route.seen_from_track(state).stream_info.signal_path.steps
        assert [s.name for s in steps] == ["Sent to renderer", "decode"]


async def test_an_error_names_what_went_wrong_in_the_transcoder(sources, transcoder):
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
    stream = await route.opened()
    assert route.seen_from_track(FAILED).error.message == "transfer closed"
    stream.failure = "The share went away"
    assert route.seen_from_track(FAILED).error.message == "The share went away"


def _step(kind: str, bit_perfect: bool) -> SignalStep:
    return SignalStep(kind, kind, bit_perfect=bit_perfect)


@pytest.mark.parametrize(
    "transcoder_steps, renderer_steps, access, bit_perfect",
    [
        ([("encode", True)], [("zero_padding", True)], DeviceAccess.EXCLUSIVE, True),
        # It does not say that it only padded them.
        ([("encode", True)], [], DeviceAccess.EXCLUSIVE, False),
        (
            [("resample", False), ("encode", True)],
            [("zero_padding", True)],
            DeviceAccess.EXCLUSIVE,
            False,
        ),
        ([("encode", False)], [], DeviceAccess.EXCLUSIVE, False),
        ([("encode", True)], [("peq", False)], DeviceAccess.EXCLUSIVE, False),
        ([("encode", True)], [], DeviceAccess.SHARED, False),
    ],
)
async def test_bits_are_kept_only_if_transcoder_and_renderer_both_keep_them(
    sources, transcoder, transcoder_steps, renderer_steps, access, bit_perfect
):
    route = await sources.bind(TRACK, TO_FLAC, SERVER)
    stream = await route.opened()
    stream.source_format = AudioFormatInfo(96000, 2, 24, "PCM24_LE")
    stream.signal_path = SignalPath([_step(*step) for step in transcoder_steps])
    state = StreamState(
        state=AudioGraphNodeState.STREAMING,
        stream_info=StreamInfo(
            format=AudioFormatInfo(96000, 2, 24, "PCM24_LE"),
            device=DeviceInfo(AudioFormatInfo(96000, 2, 32, "PCM32_LE"), access),
            signal_path=SignalPath([_step(*step) for step in renderer_steps]),
        ),
    )
    assert route.seen_from_track(state).stream_info.lossless_path is bit_perfect


@pytest.mark.parametrize("blocked", [False, True])
async def test_optional_share_discovery_falls_back_promptly(sources, modules, blocked, caplog):
    cancelled = asyncio.Event()

    class Unavailable:
        async def get_content_info(self, asset_id):
            if not blocked:
                raise OSError("private-query-value")
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    modules["library"] = Unavailable()
    source = TrackSource(source=ModuleAsset(module="library", asset_id="file"), format="audio/flac")
    assert await asyncio.wait_for(sources.passthrough(source, SERVER), 1) is None
    assert cancelled.is_set() == blocked
    assert "private-query-value" not in caplog.text
