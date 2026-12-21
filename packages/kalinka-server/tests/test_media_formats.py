"""One name per container, and whether a renderer's list covers a source."""

import pytest
from kalinka_server.media_formats import (
    DASH,
    DSD,
    FLAC,
    MP4,
    OGG,
    MediaFormat,
    PlayableFormats,
    canonical_codec,
    canonical_media_type,
    label,
)


@pytest.mark.parametrize(
    "declared, container",
    [
        ("flac", FLAC),
        ("FLAC", FLAC),
        ("audio/x-flac", FLAC),
        ("audio/x-m4a", MP4),
        ('audio/mp4; codecs="mp4a.40.2"', MP4),
        ("audio/x-dsf", DSD),
        ("audio/dff", DSD),
        (" Application/DASH+XML ", DASH),
        ("vorbis", OGG),
    ],
)
def test_every_name_a_plugin_gives_a_container_comes_to_one(declared, container):
    assert canonical_media_type(declared) == container


@pytest.mark.parametrize(
    "declared", ["Audio/WebM; codecs=opus", "application/octet-stream", "", None]
)
def test_a_name_not_known_here_is_no_container(declared):
    assert canonical_media_type(declared) is None


@pytest.mark.parametrize(
    "declared, codec",
    [("aac", "aac"), ("AAC", "aac"), ("mp4a.40.2", "aac"), (" FLAC ", "flac")],
)
def test_a_codec_is_known_by_the_spellings_plugins_give_it(declared, codec):
    assert canonical_codec(declared) == codec


@pytest.mark.parametrize("declared", ["Lossless", "pcm", "", None])
def test_a_codec_not_known_here_is_none_to_look_up(declared):
    assert canonical_codec(declared) is None


def test_nothing_is_listed_by_a_renderer_too_old_to_say():
    assert not PlayableFormats().listed


def test_a_listed_container_plays_and_another_does_not():
    formats = PlayableFormats((MediaFormat(FLAC),))
    assert formats.listed
    assert formats.plays(FLAC)
    assert not formats.plays(DSD)


def test_a_container_that_names_its_codecs_plays_only_those():
    formats = PlayableFormats((MediaFormat(MP4, ("aac", "flac")),))
    assert formats.plays(MP4, "aac")
    assert not formats.plays(MP4, "alac")


def test_a_codec_nobody_named_is_left_to_the_renderer():
    formats = PlayableFormats((MediaFormat(MP4, ("aac",)),))
    assert formats.plays(MP4)


def test_a_container_that_names_no_codecs_plays_whatever_is_inside():
    assert PlayableFormats((MediaFormat(FLAC),)).plays(FLAC, "flac")


def test_a_container_is_called_by_its_name_and_a_codec_by_its_own():
    assert label(MP4, "alac") == "Apple Lossless in MP4"
    assert label(OGG, "flac") == "FLAC in Ogg"
    assert label(MP4) == "MP4"
    assert label(DSD, "dsd") == "DSD"
    assert label(DASH) == "MPEG-DASH"


def test_a_container_is_listed_whatever_codecs_it_names():
    formats = PlayableFormats((MediaFormat(MP4, ("aac",)),))
    assert formats.lists(MP4)
    assert not formats.lists(FLAC)


def test_range_and_codec_support_must_come_from_the_same_entry():
    formats = PlayableFormats((
        MediaFormat(MP4, ("aac",), frame_ranges=True),
        MediaFormat(MP4, ("alac",)),
        MediaFormat(MP4, ("flac",), frame_ranges=True),
    ))
    assert formats.plays(MP4, "alac")
    assert not formats.plays(MP4, "alac", frame_ranges=True)
    assert formats.plays(MP4, "flac", frame_ranges=True)
