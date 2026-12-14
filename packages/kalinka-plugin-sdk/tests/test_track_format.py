import pytest

from kalinka_plugin_sdk.datamodel import Album, EntityId, EntityType, Track
from kalinka_plugin_sdk.track_format import LOSSY_CODECS, track_format


def _track(**stored):
    return Track(
        id=EntityId(id="song", type=EntityType.TRACK, source="test"),
        title="Stagger Lee",
        duration=315,
        album=Album(
            id=EntityId(id="album", type=EntityType.ALBUM, source="test"),
            title="Murder Ballads",
        ),
        **stored,
    )


FORMAT = {
    "mime_type": "audio/flac",
    "audio_codec": "flac",
    "sample_rate": 96000,
    "bits_per_sample": 24,
}


def test_a_track_from_an_older_module_says_nothing_of_its_format():
    stored = _track(**FORMAT).model_dump_json(exclude=set(FORMAT))

    again = Track.model_validate_json(stored)

    assert {field: getattr(again, field) for field in FORMAT} == dict.fromkeys(FORMAT)


def test_a_tracks_stored_format_survives_a_round_trip():
    again = Track.model_validate_json(_track(**FORMAT).model_dump_json())

    assert again.model_dump(include=set(FORMAT)) == FORMAT


def test_a_track_may_state_part_of_its_format():
    track = _track(audio_codec="mp3", sample_rate=44100)

    assert track.model_dump(mode="json", include=set(FORMAT)) == {
        "mime_type": None,
        "audio_codec": "mp3",
        "sample_rate": 44100,
        "bits_per_sample": None,
    }


def test_what_a_source_knows_goes_into_a_track_as_it_is():
    assert _track(**track_format(**FORMAT)).model_dump(include=set(FORMAT)) == FORMAT


@pytest.mark.parametrize("codec", sorted(LOSSY_CODECS))
def test_a_lossy_codec_keeps_its_rate_and_no_depth(codec):
    stored = track_format(audio_codec=codec, sample_rate=44100, bits_per_sample=16)

    assert (stored["sample_rate"], stored["bits_per_sample"]) == (44100, None)


@pytest.mark.parametrize("bits", [8, 1, None])
def test_dsd_is_one_bit_whatever_its_container_says(bits):
    stored = track_format(audio_codec="dsd", sample_rate=2822400, bits_per_sample=bits)

    assert stored["bits_per_sample"] == 1


@pytest.mark.parametrize("figure", [0, -1, None, "", "24", 44.1, True])
def test_what_is_not_a_figure_is_left_out(figure):
    stored = track_format(sample_rate=figure, bits_per_sample=figure)

    assert (stored["sample_rate"], stored["bits_per_sample"]) == (None, None)


def test_a_source_that_knows_nothing_says_nothing():
    assert track_format(mime_type="", audio_codec="") == dict.fromkeys(FORMAT)
