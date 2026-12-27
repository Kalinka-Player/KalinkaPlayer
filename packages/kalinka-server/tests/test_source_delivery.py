"""Whether a renderer can be sent a source, going by what it says it decodes."""

from dataclasses import replace

import pytest
from kalinka_plugin_sdk.direct_playback import OutputCapabilities
from kalinka_plugin_sdk.inputmodule import DirectUrl, SmbUrl, TrackSource
from kalinka_plugin_sdk.live_audio import LiveAudioRef, LivePolicy
from kalinka_plugin_sdk.transcoder import DsdToPcm, TranscodeOutput
from kalinka_server.media_formats import (
    DSD,
    FLAC,
    MP4,
    OGG,
    WAV,
    MediaFormat,
    PlayableFormats,
)
from kalinka_server.renderer_capabilities import DspCapabilities, RendererCapabilities
from kalinka_server.renderer_registry import RendererRecord
from kalinka_server.source_delivery import (
    converts_alike,
    repackaged_format,
    transcode_output,
    unplayable_reason,
)
from kalinka_server.transcoding_settings import (
    DsdFilter,
    DsdGain,
    DsdPcmRate,
    TranscodeFormat,
    TranscodeMode,
    TranscodeRate,
    TranscodingSettings,
)

BROWSER = PlayableFormats((MediaFormat(FLAC), MediaFormat(MP4, ("aac", "flac"))))


def _renderer(formats=BROWSER, name="This browser", capable=True, **stated) -> RendererRecord:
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
            RendererCapabilities(OutputCapabilities(), formats=formats, **stated)
            if capable
            else None
        ),
    )


def _source(format: str, codec=None, rate=None) -> TrackSource:
    return TrackSource(
        source=DirectUrl(url="http://example/track"),
        format=format,
        audio_codec=codec,
        sample_rate=rate,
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


DAC = (44100, 48000, 96000)
ANY = (44100, 48000, 88200, 96000, 176400, 192000)
AUTOMATIC = TranscodingSettings()
DISABLED = TranscodingSettings(mode=TranscodeMode.disabled)


def _enabled(**chosen) -> TranscodingSettings:
    return TranscodingSettings(mode=TranscodeMode.enabled, **chosen)


def _format(source, renderer, settings=AUTOMATIC):
    output = transcode_output(source, renderer, settings)
    return output and output.media_type


def _rates(source, renderer, settings=AUTOMATIC):
    output = transcode_output(source, renderer, settings)
    return output.sample_rate_hz, output.max_sample_rate_hz, output.sample_rates_hz


def test_automatic_leaves_what_the_renderer_plays_alone():
    assert _format(_source("flac"), _renderer()) is None
    assert _format(_source("audio/webm"), _renderer()) is None


LOSSLESS = PlayableFormats((MediaFormat(FLAC), MediaFormat(WAV)))


def test_automatic_converts_what_it_does_not_play_whatever_else_is_chosen():
    both = _renderer(LOSSLESS, accepted_rates=ANY)
    assert _format(_source("audio/x-dsf"), both) == WAV
    chosen = TranscodingSettings(
        format=TranscodeFormat.flac, sample_rate=TranscodeRate.r44100
    )
    assert _format(_source("audio/x-dsf"), both, chosen) == WAV
    assert _rates(_source("audio/x-dsf"), both, chosen) == (None, None, ANY)


def test_a_renderer_that_may_refuse_an_open_ended_wav_gets_flac():
    older = _renderer(LOSSLESS)
    assert _format(_source("audio/x-dsf"), older) == FLAC
    assert _format(_source("flac"), older, _enabled(format=TranscodeFormat.wav)) == FLAC


def test_enabled_applies_the_chosen_transport_even_to_playable_tracks():
    both = _renderer(LOSSLESS, output_rates=ANY)
    assert _format(_source("flac"), both, _enabled()) == WAV
    assert _format(_source("flac"), both, _enabled(format=TranscodeFormat.flac)) == FLAC
    assert _format(_source(DASH, "flac"), _renderer(), _enabled()) == FLAC


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("rate, expected", [
    (TranscodeRate.source, None),
    (TranscodeRate.r96000, None),
    (TranscodeRate.output, FLAC),
    (TranscodeRate.r44100, FLAC),
])
def test_matching_flac_uses_original_bytes_unless_joining(shared, rate, expected):
    source = _source(FLAC, rate=96000)
    if shared:
        source = source.model_copy(update={"source": SHARED.source})
    settings = _enabled(format=TranscodeFormat.flac, sample_rate=rate)
    browser = _renderer(LOSSLESS, output_rates=(48000,), music_pcm=2)
    assert _format(source, browser, settings) == expected
    assert transcode_output(source, browser, settings, continuing_pcm=True).media_type == FLAC
    assert _format(source, browser, AUTOMATIC) == WAV


def test_matching_flac_still_respects_the_renderer_and_unknown_input_rate():
    settings = _enabled(format=TranscodeFormat.flac, sample_rate=TranscodeRate.source)
    limited = _renderer(LOSSLESS, accepted_rates=(48000,))
    assert _format(_source(FLAC, rate=96000), limited, settings) == FLAC
    assert _format(_source(FLAC), limited, settings) == FLAC
    browser = _renderer(LOSSLESS, output_rates=(48000,))
    assert _format(_source(FLAC), browser, settings) is None
    assert _format(_source(FLAC, rate=44100), browser, replace(settings, sample_rate=TranscodeRate.output)) is None
    assert _format(_source(FLAC), browser, replace(settings, sample_rate=TranscodeRate.output)) == FLAC
    assert _format(_source(WAV, rate=96000), browser, settings) == FLAC


@pytest.mark.parametrize("media, codec, choice", [
    (WAV, "pcm", TranscodeFormat.wav),
    (FLAC, "flac", TranscodeFormat.flac),
    (OGG, "vorbis", TranscodeFormat.vorbis),
])
def test_matching_format_needs_no_encoder_at_the_output_rate(media, codec, choice):
    source = _source(media, codec, rate=44100)
    browser = _renderer(PlayableFormats((MediaFormat(media),)), output_rates=(48000,))
    assert _format(source, browser, _enabled(format=choice)) is None
    match = _enabled(format=choice, sample_rate=TranscodeRate.match_output)
    assert _rates(source, browser, match) == (48000, None, ())
    assert _format(_source(media, codec, rate=48000), browser, match) is None
    assert _rates(_source(media, codec, rate=96000), browser, match) == (48000, None, ())


def test_matching_uses_the_rates_the_output_plays_without_resampling():
    match = _enabled(format=TranscodeFormat.flac, sample_rate=TranscodeRate.match_output)
    dac = _renderer(LOSSLESS, accepted_rates=ANY, output_rates=(44100, 96000))
    track = _source(FLAC, rate=48000)
    assert _rates(track, dac, match) == (None, None, (44100, 96000))
    assert _format(_source(FLAC, rate=44100), dac, match) is None
    assert _format(track, _renderer(LOSSLESS), match) is None
    assert _format(track, _renderer(LOSSLESS, accepted_rates=(44100,)), match) == FLAC


def test_disabled_converts_nothing():
    assert _format(_source("audio/x-dsf"), _renderer(), DISABLED) is None
    assert _format(SHARED, _renderer(), DISABLED) is None


def test_another_format_stands_in_for_one_the_renderer_does_not_play():
    only_wav = _renderer(PlayableFormats((MediaFormat(WAV),)))
    assert _format(_source("flac"), only_wav) == WAV
    vorbis = _enabled(format=TranscodeFormat.vorbis)
    assert _format(_source("flac"), only_wav, vorbis) == WAV
    opus_only = _renderer(
        PlayableFormats((MediaFormat(FLAC), MediaFormat(OGG, ("opus",))))
    )
    assert _format(_source("flac"), opus_only, vorbis) == FLAC


def test_a_renderer_that_plays_neither_is_not_helped():
    mp3 = _renderer(PlayableFormats((MediaFormat("audio/mpeg"),)))
    assert _format(_source("flac"), mp3) is None


def test_a_codec_the_transcoder_does_not_decode_is_not_sent_to_it():
    for container in ("audio/ogg", "audio/mp4", DASH):
        assert _format(_source(container, "opus"), _renderer()) is None
        assert _format(_source(container, "opus"), _renderer(), _enabled()) is None
    assert _format(_source("audio/ogg", "vorbis"), _renderer()) == FLAC
    assert _format(_source("audio/mp4", "alac"), _renderer()) == FLAC


def test_automatic_repackages_before_it_transcodes():
    assert _format(_source(DASH, "flac"), _renderer()) is None
    flac_only = _renderer(PlayableFormats((MediaFormat(FLAC),)))
    assert _format(_source(DASH, "flac"), flac_only) == FLAC


def test_a_network_share_requires_the_service_but_only_converts_when_needed():
    assert _format(SHARED, _renderer()) is None
    assert _format(SHARED, _renderer(capable=False)) is None
    assert _format(SHARED, _renderer(PlayableFormats((MediaFormat(WAV),)))) == WAV
    assert _format(SHARED, _renderer(), _enabled()) == FLAC
    assert unplayable_reason(SHARED, _renderer(), smb_available=True) is None
    assert (
        unplayable_reason(SHARED, _renderer(capable=False))
        == "This browser needs the transcoder to play from a network share, "
        "and it is off or not running"
    )


def test_what_only_runs_forward_or_live_is_never_transcoded():
    sequential = TrackSource(
        source=DirectUrl(url="http://example/live"), format="audio/ogg", sequential=True
    )
    live = TrackSource(
        source=LiveAudioRef(live_source_id="line-in"),
        format="application/vnd.kalinka.pcm",
        live_policy=LivePolicy(),
        sequential=True,
    )
    for source in (sequential, live):
        for settings in (AUTOMATIC, _enabled()):
            assert _format(source, _renderer(), settings) is None


def test_automatic_leaves_a_rate_the_output_plays_alone():
    dac = _renderer(output_rates=DAC, accepted_rates=DAC)
    assert _format(_source("flac", rate=96000), dac) is None
    assert _format(_source("flac"), dac) is None
    assert _format(_source("flac", rate=192000), _renderer(accepted_rates=ANY)) is None


def test_automatic_converts_a_rate_the_output_refuses():
    dac = _renderer(PlayableFormats(), output_rates=DAC, accepted_rates=DAC)
    for source in (_source("flac", rate=88200), _source("mp3", rate=32000)):
        assert _rates(source, dac) == (None, 96000, DAC)


def test_a_rate_no_renderer_is_asked_about_is_not_taken_for_refused():
    dac = _renderer(PlayableFormats(), output_rates=DAC, accepted_rates=DAC)
    assert _format(_source("wav", rate=37800), dac) is None


def test_automatic_sends_no_more_than_a_resampling_output_plays():
    mixing = _renderer(PlayableFormats(), output_rates=(48000,), accepted_rates=ANY)
    assert _rates(_source("flac", rate=192000), mixing) == (None, 48000, ANY)
    assert _format(_source("audio/mp4", "alac", rate=96000), mixing) == WAV
    assert _format(_source("flac", rate=44100), mixing) is None


def test_lossy_audio_is_not_made_larger_to_lower_its_rate():
    mixing = _renderer(PlayableFormats(), output_rates=(44100,), accepted_rates=ANY)
    assert _format(_source("mp3", rate=48000), mixing) is None


@pytest.mark.parametrize(
    "stated", [("audio/mp4", "aac"), ("audio/mp4", None), ("audio/aac", None)]
)
def test_the_stated_rate_of_aac_is_not_relied_on(stated):
    dac = _renderer(PlayableFormats(), output_rates=DAC, accepted_rates=DAC)
    assert _format(_source(*stated, rate=24000), dac) is None


def test_a_chosen_rate_is_asked_for_among_those_the_output_takes():
    source = _source("flac", rate=96000)
    dac = _renderer(output_rates=(48000,), accepted_rates=DAC)
    fixed = _enabled(sample_rate=TranscodeRate.r192000)
    assert _rates(source, dac, fixed) == (192000, None, DAC)
    as_it_is = _enabled(sample_rate=TranscodeRate.source)
    assert _rates(source, dac, as_it_is) == (None, None, DAC)
    assert _rates(source, dac, _enabled()) == (None, 48000, DAC)


def test_vorbis_goes_no_higher_than_48_khz():
    ogg = PlayableFormats((MediaFormat(OGG, ("vorbis",)),))

    def rates(chosen, **capabilities):
        settings = _enabled(format=TranscodeFormat.vorbis, sample_rate=chosen)
        return _rates(_source("flac"), _renderer(ogg, **capabilities), settings)

    assert rates(TranscodeRate.source) == (None, 48000, ())
    assert rates(TranscodeRate.match_output, output_rates=(96000,)) == (48000, None, ())
    assert rates(TranscodeRate.output, output_rates=(44100,)) == (None, 44100, ())
    assert rates(TranscodeRate.r96000, accepted_rates=DAC) == (
        48000,
        None,
        (44100, 48000),
    )
    assert rates(TranscodeRate.r44100) == (44100, None, ())


def test_dsd_is_converted_as_set_in_automatic_too():
    chosen = dict(
        dsd_pcm_rate=DsdPcmRate.x2, dsd_filter=DsdFilter.wide, dsd_gain_db=DsdGain.full
    )
    dsd = _source("audio/x-dsf")
    output = transcode_output(dsd, _renderer(), _enabled(**chosen))
    assert output.dsd == DsdToPcm("2x", "wide", "6")
    output = transcode_output(dsd, _renderer(), TranscodingSettings(**chosen))
    assert output.dsd == DsdToPcm("2x", "wide", "6")


DSD_READER = PlayableFormats((MediaFormat(FLAC), MediaFormat(WAV), MediaFormat(DSD)))
DSD64, DSD128 = 2822400, 5644800


def _plays_dsd(*rates, **stated):
    return _renderer(DSD_READER, dsd_rates=rates, accepted_rates=ANY, **stated)


def test_a_shared_dsd_track_keeps_native_output_or_converts_for_pcm():
    track = TrackSource(
        source=SmbUrl(url="smb://nas/music/a.dsf"), format="audio/dsf", sample_rate=DSD64
    )
    assert _format(track, _plays_dsd(DSD64)) is None
    assert _format(track, _plays_dsd()) == WAV
    assert _format(track, _plays_dsd(DSD64), _enabled(format=TranscodeFormat.flac)) == FLAC


def test_dsd_the_dac_takes_is_sent_as_it_is():
    dac = _plays_dsd(DSD64)
    assert _format(_source("audio/x-dsf", rate=DSD64), dac) is None
    assert _format(_source("audio/x-dsf"), dac) is None, "its rate is unknown"


def test_dsd_that_would_not_leave_the_renderer_as_dsd_is_converted_here():
    assert _format(_source("audio/x-dsf", rate=DSD128), _plays_dsd(DSD64)) == WAV
    assert _format(_source("audio/x-dsf"), _plays_dsd()) == WAV


def test_a_renderer_too_old_to_say_what_dsd_it_plays_converts_it_itself():
    older = _renderer(DSD_READER, accepted_rates=ANY)
    assert _format(_source("audio/x-dsf", rate=DSD64), older) is None


DIRECT = DspCapabilities(dsd_to_pcm=False)


def test_direct_output_converts_nothing_the_renderer_reads():
    dac = _plays_dsd(dsp=DIRECT, output_rates=DAC)
    for source in (_source("flac", rate=192000), _source("audio/x-dsf", rate=DSD64)):
        for settings in (AUTOMATIC, _enabled(sample_rate=TranscodeRate.r44100)):
            assert _format(source, dac, settings) is None


def test_direct_output_gets_what_it_cannot_read_with_every_sample_as_it_was():
    dac = _renderer(LOSSLESS, dsp=DIRECT, accepted_rates=ANY, output_rates=DAC)
    chosen = _enabled(
        format=TranscodeFormat.vorbis, sample_rate=TranscodeRate.r44100
    )
    assert transcode_output(SHARED, dac, chosen) is None
    source = _source("audio/mp4", "alac", rate=192000)
    assert transcode_output(source, dac, chosen) == TranscodeOutput(WAV)
    shared_alac = source.model_copy(update={"source": SmbUrl(url="smb://nas/music/a.m4a")})
    assert transcode_output(shared_alac, dac, chosen) == TranscodeOutput(WAV)
    older = _renderer(LOSSLESS, dsp=DIRECT)
    assert transcode_output(shared_alac, older, AUTOMATIC) == TranscodeOutput(FLAC)
    assert transcode_output(SHARED, older, AUTOMATIC) is None
    assert _format(SHARED, dac, DISABLED) is None


def test_direct_output_is_never_sent_dsd_as_pcm():
    dac = _renderer(LOSSLESS, dsp=DIRECT, accepted_rates=ANY)
    assert _format(_source("audio/x-dsf"), dac, _enabled()) is None


@pytest.mark.parametrize(
    "source, changed, alike",
    [
        (_source("flac", rate=44100), {"dsd": DsdToPcm(gain="6")}, True),
        (_source("dsd"), {"dsd": DsdToPcm(gain="6")}, False),
        (_source("audio/dsd"), {"dsd": DsdToPcm(gain="6")}, False),
        (_source("flac", rate=44100), {"max_sample_rate_hz": 48000}, True),
        (_source("flac", rate=44100), {"sample_rate_hz": 44100}, True),
        (_source("flac", rate=96000), {"max_sample_rate_hz": 48000}, False),
        (_source("flac"), {"max_sample_rate_hz": 48000}, False),
        (_source("flac", rate=44100), {"sample_rate_hz": 96000}, False),
    ],
)
def test_only_what_touches_the_source_makes_conversions_differ(source, changed, alike):
    base = TranscodeOutput()
    assert converts_alike(source, base, replace(base, **changed)) is alike
    assert converts_alike(source, base, base)
    assert not converts_alike(source, None, base)


def test_no_vorbis_rate_in_common_uses_lossless_transport():
    renderer = _renderer(
        PlayableFormats((MediaFormat(OGG, ("vorbis",)), MediaFormat(FLAC))),
        accepted_rates=(96000,), output_rates=(96000,), music_pcm=2,
    )
    result = transcode_output(
        _source("audio/flac", rate=96000), renderer, _enabled(format=TranscodeFormat.vorbis)
    )
    assert result.media_type == FLAC
    assert result.sample_rates_hz == (96000,)


def test_vorbis_only_without_an_accepted_rate_cannot_convert_dsd():
    renderer = _renderer(
        PlayableFormats((MediaFormat(OGG, ("vorbis",)),)),
        accepted_rates=(96000,), output_rates=(96000,), music_pcm=2,
    )
    assert transcode_output(_source(DSD), renderer, _enabled(format=TranscodeFormat.vorbis)) is None
