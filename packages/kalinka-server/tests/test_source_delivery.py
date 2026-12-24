"""Whether a renderer can be sent a source, going by what it says it decodes."""

from kalinka_plugin_sdk.direct_playback import OutputCapabilities
from kalinka_plugin_sdk.inputmodule import DirectUrl, SmbUrl, TrackSource
from kalinka_plugin_sdk.live_audio import LiveAudioRef, LivePolicy
from kalinka_server.media_formats import FLAC, MP4, WAV, MediaFormat, PlayableFormats
from kalinka_server.renderer_capabilities import RendererCapabilities
from kalinka_server.renderer_registry import RendererRecord
from kalinka_server.source_delivery import (
    repackaged_format,
    transcoded_format,
    unplayable_reason,
)

BROWSER = PlayableFormats((MediaFormat(FLAC), MediaFormat(MP4, ("aac", "flac"))))


def _renderer(formats=BROWSER, name="This browser", capable=True) -> RendererRecord:
    return RendererRecord(
        renderer_id="rid",
        instance_id="instance",
        friendly_name=name,
        software_version="0.0.0",
        kind="web",
        platform={},
        connected_at=0.0,
        last_seen=0.0,
        capabilities=(
            RendererCapabilities(output=OutputCapabilities(), formats=formats)
            if capable
            else None
        ),
    )


def _source(format: str, codec=None) -> TrackSource:
    return TrackSource(
        source=DirectUrl(url="http://example/track"), format=format, audio_codec=codec
    )


def test_a_source_in_a_listed_container_is_played():
    assert unplayable_reason(_source("flac"), _renderer()) is None


def test_a_source_in_an_unlisted_container_is_refused_by_name():
    assert (
        unplayable_reason(_source("audio/x-dsf", "dsd"), _renderer())
        == "This browser cannot play DSD"
    )


def test_a_codec_the_container_does_not_list_is_refused_by_name():
    assert (
        unplayable_reason(_source("audio/mp4", "alac"), _renderer())
        == "This browser cannot play Apple Lossless in MP4"
    )


def test_a_codec_is_matched_however_the_plugin_spells_it():
    for spelling in ("AAC", "mp4a.40.2", "aac"):
        assert unplayable_reason(_source("audio/mp4", spelling), _renderer()) is None
    assert (
        unplayable_reason(_source("audio/mp4", "ALAC"), _renderer())
        == "This browser cannot play Apple Lossless in MP4"
    )


def test_a_codec_in_a_plugins_own_words_is_left_to_the_renderer():
    assert unplayable_reason(_source("audio/mp4", "Lossless"), _renderer()) is None


def test_a_container_it_does_not_read_is_named_whatever_is_inside():
    assert (
        unplayable_reason(_source("application/dash+xml", "flac"), _renderer())
        == "This browser cannot play MPEG-DASH"
    )


def test_a_source_in_no_container_known_by_name_is_left_to_the_renderer():
    for declared in ("", "application/octet-stream", "audio/webm"):
        assert unplayable_reason(_source(declared), _renderer()) is None


def test_a_renderer_without_a_name_is_still_named():
    assert (
        unplayable_reason(_source("audio/x-musepack"), _renderer(name=""))
        == "This renderer cannot play Musepack"
    )


def test_a_renderer_that_lists_nothing_is_sent_everything():
    assert (
        unplayable_reason(_source("audio/x-dsf"), _renderer(PlayableFormats())) is None
    )


def test_a_renderer_too_old_to_say_what_it_plays_is_sent_everything():
    assert unplayable_reason(_source("audio/x-dsf"), _renderer(capable=False)) is None


def test_live_audio_is_not_a_container_to_look_up():
    live = TrackSource(
        source=LiveAudioRef(live_source_id="line-in"),
        format="application/vnd.kalinka.pcm",
        sequential=True,
        live_policy=LivePolicy(),
    )
    assert unplayable_reason(live, _renderer()) is None


DASH = "application/dash+xml"
NATIVE = PlayableFormats((MediaFormat(FLAC), MediaFormat(DASH, ("aac", "flac"))))


def test_dash_is_repackaged_as_mp4_for_a_renderer_that_plays_only_that():
    assert repackaged_format(_source(DASH, "flac"), _renderer()) == MP4


def test_dash_of_an_unnamed_codec_is_repackaged_on_the_benefit_of_the_doubt():
    assert repackaged_format(_source(DASH), _renderer()) == MP4


def test_dash_goes_as_it_is_to_a_renderer_that_plays_it():
    assert repackaged_format(_source(DASH, "flac"), _renderer(NATIVE)) is None


def test_dash_of_a_codec_the_renderer_does_not_decode_in_mp4_is_left_alone():
    aac_only = PlayableFormats((MediaFormat(MP4, ("aac",)),))
    assert repackaged_format(_source(DASH, "flac"), _renderer(aac_only)) is None


def test_nothing_else_is_repackaged():
    assert repackaged_format(_source("audio/x-dsf"), _renderer()) is None
    assert repackaged_format(_source("flac"), _renderer()) is None


def test_a_renderer_that_lists_nothing_is_sent_dash_as_it_is():
    assert repackaged_format(_source(DASH), _renderer(PlayableFormats())) is None
    assert repackaged_format(_source(DASH), _renderer(capable=False)) is None


def test_a_sequential_source_is_never_repackaged():
    sequential = TrackSource(
        source=DirectUrl(url="http://example/live.mpd"), format=DASH, sequential=True
    )
    assert repackaged_format(sequential, _renderer()) is None


SHARED = TrackSource(source=SmbUrl(url="smb://nas/music/a.flac"), format="flac")


def test_what_the_renderer_plays_is_never_transcoded():
    assert transcoded_format(_source("flac"), _renderer(), FLAC) is None
    assert transcoded_format(_source("audio/webm"), _renderer(), FLAC) is None


def test_what_it_does_not_play_is_transcoded_to_the_preferred_format():
    both = _renderer(PlayableFormats((MediaFormat(FLAC), MediaFormat(WAV))))
    assert transcoded_format(_source("audio/x-dsf"), both, FLAC) == FLAC
    assert transcoded_format(_source("audio/x-dsf"), both, WAV) == WAV


def test_the_other_format_stands_in_for_one_the_renderer_does_not_play():
    only_wav = _renderer(PlayableFormats((MediaFormat(WAV),)))
    assert transcoded_format(_source("flac"), only_wav, FLAC) == WAV
    assert transcoded_format(_source("audio/x-dsf"), _renderer(), WAV) == FLAC


def test_a_renderer_that_plays_neither_is_not_helped():
    mp3 = _renderer(PlayableFormats((MediaFormat("audio/mpeg"),)))
    assert transcoded_format(_source("flac"), mp3, FLAC) is None


def test_a_codec_the_transcoder_does_not_decode_is_not_sent_to_it():
    for container in ("audio/ogg", "audio/mp4", DASH):
        assert transcoded_format(_source(container, "opus"), _renderer(), FLAC) is None
    assert transcoded_format(_source("audio/ogg", "vorbis"), _renderer(), FLAC) == FLAC
    assert transcoded_format(_source("audio/mp4", "alac"), _renderer(), FLAC) == FLAC


def test_repackaging_comes_before_transcoding():
    assert transcoded_format(_source(DASH, "flac"), _renderer(), FLAC) is None
    flac_only = _renderer(PlayableFormats((MediaFormat(FLAC),)))
    assert transcoded_format(_source(DASH, "flac"), flac_only, FLAC) == FLAC


def test_a_network_share_takes_the_transcoder_whatever_the_renderer_plays():
    assert transcoded_format(SHARED, _renderer(), FLAC) == FLAC
    assert transcoded_format(SHARED, _renderer(capable=False), WAV) == WAV
    assert (
        unplayable_reason(SHARED, _renderer(capable=False))
        == "This browser cannot read a network share without the transcoder"
    )


def test_a_sequential_source_is_never_transcoded():
    sequential = TrackSource(
        source=DirectUrl(url="http://example/live"), format="audio/ogg", sequential=True
    )
    assert transcoded_format(sequential, _renderer(), FLAC) is None
