import pytest
from pydantic import ValidationError

from kalinka_plugin_sdk.inputmodule import (
    DirectUrl,
    DiscImage,
    ModuleAsset,
    SmbUrl,
    TrackSource,
)
from kalinka_plugin_sdk.datamodel import PlaybackState

URL = DirectUrl(url="http://example.com/live")


def test_codec_metadata_is_optional_and_independent_of_the_source_format():
    legacy = TrackSource(source=URL, format="audio/flac")
    assert legacy.audio_codec is None
    assert PlaybackState.model_validate({"mime_type": "audio/flac"}).audio_codec is None

    source = TrackSource(source=URL, format="application/dash+xml", audio_codec="flac")
    assert TrackSource.model_validate_json(source.model_dump_json()) == source
    state = PlaybackState(mime_type=source.format, audio_codec=source.audio_codec)
    assert state.model_dump()["mime_type"] == "application/dash+xml"
    assert (
        PlaybackState.model_validate_json(state.model_dump_json()).audio_codec == "flac"
    )


def test_a_refused_share_address_keeps_its_password_out_of_the_error():
    with pytest.raises(ValidationError) as refused:
        SmbUrl(url="smb://me:hunter2@nas/music/a.flac")
    assert "hunter2" not in repr(refused.value)


def test_a_sequential_source_may_start_partway_through_its_track():
    source = TrackSource(
        source=URL, format="ogg", sequential=True, timeline_offset_ms=45000
    )
    assert source.timeline_offset_ms == 45000


def test_only_a_sequential_source_has_a_timeline_offset():
    with pytest.raises(ValidationError):
        TrackSource(source=URL, format="ogg", timeline_offset_ms=45000)


def test_disc_image_requires_a_positive_interval_and_a_seekable_track():
    disc = DiscImage(
        asset=ModuleAsset(module="localfiles", asset_id="disc"),
        format="audio/flac",
        start_frame=588,
        end_frame=1176,
        sample_rate_hz=44100,
    )
    for invalid in [
        dict(start_frame=-1), dict(end_frame=588), dict(sample_rate_hz=0),
        dict(end_frame=1 << 64), dict(sample_rate_hz=1 << 32),
    ]:
        with pytest.raises(ValidationError):
            DiscImage.model_validate(disc.model_dump() | invalid)
    track = TrackSource(source=URL, format="audio/wav", disc_image=disc)
    assert TrackSource.model_validate_json(track.model_dump_json()) == track
    with pytest.raises(ValidationError):
        TrackSource(source=URL, format="audio/wav", disc_image=disc, sequential=True)
