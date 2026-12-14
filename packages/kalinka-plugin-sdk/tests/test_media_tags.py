"""Reading a track's tags and cover straight from its file."""

import io
import shutil
import struct
from pathlib import Path

import numpy as np
import pytest
import soundfile
from mutagen.apev2 import APEBinaryValue, APEv2
from mutagen.flac import FLAC, Picture
from mutagen.id3 import PictureType
from mutagen.musepack import Musepack
from PIL import Image

from kalinka_plugin_sdk.media.folder_art import LocalFiles, find_folder_cover
from kalinka_plugin_sdk.media.formats import is_supported_audio_file, media_type_of
from kalinka_plugin_sdk.media.images import resize_to_jpeg
from kalinka_plugin_sdk.media.musepack import ape_comments, open_musepack
from kalinka_plugin_sdk.media.tags import (
    TagSummary,
    read_cover,
    read_summary,
    title_from_filename,
)
from kalinka_plugin_sdk.media.unplayable import UnplayableFile

MUSEPACK = Path(__file__).resolve().parents[2] / "kalinka-renderer" / "tests" / "data"


def _png(width=300, height=300, colour=(200, 30, 50)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(out, format="PNG")
    return out.getvalue()


def _dsf(bit_order: int) -> bytes:
    """A stereo DSD64 file of one block, its samples all silence."""
    block = 4096
    data = bytes([0x69]) * (block * 2)
    fmt = b"fmt " + struct.pack(
        "<QIIIIIIQII", 52, 1, 0, 2, 2, 2822400, bit_order, block * 8, block, 0
    )
    body = b"data" + struct.pack("<Q", 12 + len(data)) + data
    size = 28 + len(fmt) + len(body)
    return b"DSD " + struct.pack("<QQQ", 28, size, 0) + fmt + body


def _flac(path, cover=None, **tags):
    soundfile.write(str(path), np.zeros(44100, dtype="int16"), 44100, format="FLAC")
    flac = FLAC(str(path))
    for key, value in tags.items():
        flac[key] = value
    if cover is not None:
        picture = Picture()
        picture.type = PictureType.COVER_FRONT
        picture.mime = "image/png"
        picture.data = cover
        flac.add_picture(picture)
    flac.save()
    return path


def test_a_tagged_flac_is_summarised(tmp_path):
    path = _flac(
        tmp_path / "01 So What.flac",
        cover=_png(),
        title="So What",
        artist="Miles Davis",
        album="Kind of Blue",
        albumartist="Miles Davis",
        tracknumber="1/5",
        discnumber="1",
        date="1959-08-17",
    )

    assert read_summary(str(path)) == TagSummary(
        title="So What",
        artist="Miles Davis",
        album="Kind of Blue",
        album_artist="Miles Davis",
        track_number=1,
        disc_number=1,
        year=1959,
        duration_s=pytest.approx(1.0, abs=0.01),
        codec="flac",
        has_cover=True,
        sample_rate=44100,
        bits_per_sample=16,
    )
    assert read_cover(str(path)) == _png()


def test_a_tagged_musepack_is_summarised(tmp_path):
    path = tmp_path / "03 Ladder.mpc"
    shutil.copyfile(MUSEPACK / "ladder.mpc", path)
    mpc = Musepack(path)
    mpc.add_tags()
    mpc.tags.update(
        {
            "Title": "Ladder",
            "Artist": "The Sines",
            "Album": "Test Tones",
            "Album Artist": "Various Artists",
            "Track": "3/10",
            "Disc": "2",
            "Year": "2024",
        }
    )
    mpc.tags["Cover Art (Front)"] = APEBinaryValue(b"front.png\0" + _png())
    mpc.save()

    assert read_summary(str(path)) == TagSummary(
        title="Ladder",
        artist="The Sines",
        album="Test Tones",
        album_artist="Various Artists",
        track_number=3,
        disc_number=2,
        year=2024,
        duration_s=pytest.approx(6.0, abs=0.01),
        codec="musepack",
        has_cover=True,
        sample_rate=44100,
    )
    assert read_cover(str(path)) == _png()


def test_an_untagged_sv7_musepack_is_read(tmp_path):
    summary = read_summary(str(MUSEPACK / "click.mpc"))

    assert summary.codec == "musepack" and summary.title is None
    assert summary.duration_s == pytest.approx(0.065, abs=0.001)


def test_a_musepack_stream_older_than_sv7_is_unplayable(tmp_path):
    path = tmp_path / "old.mpc"
    path.write_bytes(struct.pack("<II", (5 << 11) | (128 << 23), 100) + bytes(1024))

    with open(path, "rb") as audio, pytest.raises(UnplayableFile, match="SV5"):
        open_musepack(audio)
    assert read_summary(str(path)) is None
    assert read_cover(str(path)) is None


def test_ape_items_are_named_as_vorbis_comments():
    tags = APEv2()
    tags["TRACK"] = "3/10"
    tags["Album Artist"] = "Various Artists"
    tags["Artist"] = ["One", "", "Two"]
    tags["Comment"] = ""
    tags["Cover Art (Front)"] = APEBinaryValue(b"front.png\0image")

    assert ape_comments(tags) == {
        "tracknumber": ["3/10"],
        "albumartist": ["Various Artists"],
        "artist": ["One", "Two"],
    }
    assert ape_comments(None) == {}


def test_an_untagged_file_has_an_empty_summary(tmp_path):
    path = tmp_path / "take.wav"
    soundfile.write(str(path), np.zeros(4410, dtype="int16"), 44100, format="WAV")

    summary = read_summary(str(path))

    assert summary.title is None and summary.codec == "pcm" and not summary.has_cover
    assert read_cover(str(path)) is None


@pytest.mark.parametrize(
    "name, subtype, rate, bits",
    [
        ("take.flac", "PCM_24", 96000, 24),
        ("take.wav", "PCM_24", 192000, 24),
        ("take.wav", "PCM_16", 48000, 16),
    ],
)
def test_a_summary_says_the_rate_and_depth_a_file_keeps(
    tmp_path, name, subtype, rate, bits
):
    path = tmp_path / name
    soundfile.write(str(path), np.zeros(rate // 10, dtype="int32"), rate, subtype=subtype)

    summary = read_summary(str(path))

    assert (summary.sample_rate, summary.bits_per_sample) == (rate, bits)


def test_a_lossy_file_has_a_rate_and_no_depth(tmp_path):
    path = tmp_path / "take.ogg"
    soundfile.write(
        str(path), np.zeros(4410, dtype="float32"), 44100, format="OGG", subtype="VORBIS"
    )

    summary = read_summary(str(path))

    assert (summary.codec, summary.sample_rate, summary.bits_per_sample) == (
        "vorbis",
        44100,
        None,
    )


def test_a_dsf_file_is_one_bit_whatever_its_bit_order(tmp_path):
    path = tmp_path / "take.dsf"
    path.write_bytes(_dsf(bit_order=8))

    summary = read_summary(str(path))

    assert (summary.codec, summary.sample_rate, summary.bits_per_sample) == (
        "dsd",
        2822400,
        1,
    )


def test_a_file_that_is_not_what_its_name_says_is_skipped(tmp_path):
    path = tmp_path / "broken.flac"
    path.write_bytes(b"not a flac at all")

    assert read_summary(str(path)) is None


def test_an_unknown_format_is_not_read(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("hello")

    assert read_summary(str(path)) is None
    assert not is_supported_audio_file(str(path))


def test_formats_are_named_by_extension_alone():
    assert media_type_of("smb://nas/music/Symphony #5.flac") == "audio/flac"
    assert media_type_of("/music/Ladder.MPC") == "audio/x-musepack"
    assert media_type_of("/music/Ladder.mp+") == "audio/x-musepack"
    assert media_type_of("/music/Ladder.MPP") == "audio/x-musepack"
    assert is_supported_audio_file("/media/kalinka/X/Kind of Blue/01.m4a")
    assert not is_supported_audio_file("/media/kalinka/X/._01.m4a")


@pytest.mark.parametrize(
    "name, title",
    [
        ("01 So What.flac", "So What"),
        ("01 - So What.flac", "So What"),
        ("03. Blue in Green.mp3", "Blue in Green"),
        ("So What.flac", "So What"),
        ("1999.flac", "1999"),
    ],
)
def test_a_title_falls_back_to_the_file_name(name, title):
    assert title_from_filename(f"/x/{name}") == title


def test_cover_art_is_resized_to_a_jpeg():
    jpeg = resize_to_jpeg(_png(1200, 1000), 230)

    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.format == "JPEG" and max(image.size) == 230


def test_what_is_not_an_image_is_not_resized():
    assert resize_to_jpeg(b"nope", 230) is None


def test_a_folder_cover_is_found_on_the_local_filesystem(tmp_path):
    (tmp_path / "01.flac").write_bytes(b"")
    (tmp_path / "cover.png").write_bytes(_png())
    (tmp_path / "back.png").write_bytes(_png())

    found = find_folder_cover(LocalFiles(), str(tmp_path))

    assert found.path == str(tmp_path / "cover.png")
