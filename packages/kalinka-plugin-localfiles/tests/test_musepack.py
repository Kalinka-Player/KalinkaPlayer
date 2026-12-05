"""Musepack in My Library: what is indexed, its APEv2 tags and cover, the
ReplayGain mpcgain writes into the stream header, and how it is served."""

import io
import logging
import mimetypes
import shutil
import struct
from pathlib import Path

import pytest
from mutagen.apev2 import APEBinaryValue
from mutagen.musepack import Musepack
from PIL import Image

from kalinka_plugin_localfiles.audio_formats import analysis_refusal
from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import (
    FileIndexer,
    is_supported_audio_file,
)
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.indexer.tag_ids import tag_ids_from_raw
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule
from kalinka_plugin_localfiles.storage.local import LocalStorage

DATA = Path(__file__).resolve().parents[2] / "kalinka-renderer" / "tests" / "data"
#: SV8, 6 s at 44100 Hz, with no ReplayGain measured.
LADDER = DATA / "ladder.mpc"
#: SV7, with the ReplayGain mpcgain measured in its header.
CLICK = DATA / "click.mpc"
LOCAL = LocalStorage()
RECORDING = "8a1f6b2e-0c55-4d3f-9a7e-2b4c6d8e0f11"
TAGS = {
    "Title": "Ladder",
    "Artist": "The Sines",
    "Album": "Test Tones",
    "Album Artist": "Various Artists",
    "Track": "3/10",
    "Disc": "2/2",
    "Year": "2024",
    "Genre": "Electronic",
    "MUSICBRAINZ_TRACKID": RECORDING,
    "REPLAYGAIN_TRACK_GAIN": "-6.50 dB",
    "REPLAYGAIN_TRACK_PEAK": "0.988",
    "REPLAYGAIN_ALBUM_GAIN": "-4.25 dB",
    "REPLAYGAIN_ALBUM_PEAK": "0.999",
}


def _cover_png(color):
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buf, "PNG")
    return buf.getvalue()


def _musepack(path, source=LADDER, tags=TAGS, pictures=None):
    shutil.copyfile(source, path)
    audio = Musepack(path)
    audio.add_tags()
    for key, value in tags.items():
        audio.tags[key] = value
    for key, value in (pictures or {}).items():
        audio.tags[key] = APEBinaryValue(value)
    audio.save()
    return path


def _with_sv8_replaygain(path):
    """The ladder as mpcgain leaves it: the header's ReplayGain packet filled
    in with what it measured, -13.19 dB at a peak of 0.834."""
    data = LADDER.read_bytes()
    unmeasured = b"RG\x0c\x01" + bytes(8)
    assert data.count(unmeasured) == 1
    path.write_bytes(
        data.replace(unmeasured, b"RG\x0c\x01" + bytes.fromhex("4e0258bb4e0258bb"))
    )
    return path


def _sv5(path):
    dword = (5 << 11) | (128 << 23)
    path.write_bytes(struct.pack("<II", dword, 100) + bytes(1024))
    return path


def _indexer(tmp_path):
    return FileIndexer(LocalFilesConfig(db_path=str(tmp_path / "db")), None)


@pytest.mark.parametrize(
    "name",
    [
        "track.mpc",
        "TRACK.MPC",
        "smb://nas/music/Symphony #5.mpc",
        "track.mp+",
        "TRACK.MPP",
    ],
)
def test_musepack_files_are_indexed(name):
    assert is_supported_audio_file(name)


def test_tags_and_stream_of_a_musepack_file(tmp_path):
    path = _musepack(tmp_path / "ladder.mpc")

    metadata = _indexer(tmp_path)._extract_metadata(LOCAL, str(path))

    assert metadata["format"] == "audio/x-musepack"
    assert metadata["title"] == "Ladder"
    assert metadata["artist"] == "The Sines"
    assert metadata["album"] == "Test Tones"
    assert metadata["track_number"] == 3
    assert metadata["disc_number"] == 2
    assert metadata["year"] == 2024
    assert metadata["genre"] == "Electronic"
    assert metadata["replaygain_gain"] == -6.5
    assert metadata["replaygain_peak"] == 0.988
    assert metadata["replaygain_album_gain"] == -4.25
    assert metadata["replaygain_album_peak"] == 0.999
    assert metadata["duration"] == 6
    assert metadata["raw_tags"]["albumartist"] == ["Various Artists"]
    assert metadata["raw_tags"]["tracknumber"] == ["3/10"]
    assert tag_ids_from_raw(metadata["raw_tags"]).recording == RECORDING
    assert "album_art" not in metadata
    stream = metadata["stream_info"]
    assert stream["codec"] == "musepack"
    assert stream["sample_rate"] == 44100
    assert stream["channels"] == 2
    assert stream["bits_per_sample"] is None
    assert stream["bitrate"] > 0


def test_an_item_of_several_values_keeps_them_all(tmp_path):
    path = _musepack(tmp_path / "ladder.mpc", tags={"Artist": ["One", "Two"]})

    metadata = _indexer(tmp_path)._extract_metadata(LOCAL, str(path))

    assert metadata["artist"] == "One"
    assert metadata["raw_tags"]["artist"] == ["One", "Two"]


@pytest.mark.parametrize("name", ["click.mpc", "click.mp+", "click.mpp"])
def test_an_sv7_file_is_read_too(tmp_path, name):
    path = _musepack(tmp_path / name, source=CLICK)

    metadata = _indexer(tmp_path)._extract_metadata(LOCAL, str(path))

    assert metadata["title"] == "Ladder"
    assert metadata["stream_info"]["codec"] == "musepack"
    assert metadata["stream_info"]["sample_rate"] == 44100


@pytest.mark.parametrize(
    "make, gain, peak",
    [
        (lambda tmp: shutil.copyfile(CLICK, tmp / "click.mpc"), 9.27, 0.2297),
        (lambda tmp: _with_sv8_replaygain(tmp / "ladder.mpc"), -13.19, 0.834),
    ],
    ids=["sv7", "sv8"],
)
def test_replaygain_comes_from_the_header_when_the_tags_carry_none(
    tmp_path, make, gain, peak
):
    """The peaks match what decoding the files gives, so mutagen's halved
    peaks are doubled."""
    path = make(tmp_path)

    metadata = _indexer(tmp_path)._extract_metadata(LOCAL, str(path))

    assert metadata["replaygain_gain"] == pytest.approx(gain, abs=0.01)
    assert metadata["replaygain_peak"] == pytest.approx(peak, abs=0.001)
    assert metadata["replaygain_album_gain"] == pytest.approx(gain, abs=0.01)
    assert metadata["replaygain_album_peak"] == pytest.approx(peak, abs=0.001)


def test_replaygain_tags_win_over_the_header(tmp_path):
    path = _musepack(tmp_path / "click.mpc", source=CLICK)

    metadata = _indexer(tmp_path)._extract_metadata(LOCAL, str(path))

    assert metadata["replaygain_gain"] == -6.5
    assert metadata["replaygain_peak"] == 0.988


def test_a_gain_and_its_peak_come_from_one_measurement(tmp_path):
    """A tag's gain is not paired with the header's peak; the album pair the
    tags lack still comes from the header."""
    path = _musepack(
        tmp_path / "click.mpc",
        source=CLICK,
        tags={"REPLAYGAIN_TRACK_GAIN": "-6.50 dB"},
    )

    metadata = _indexer(tmp_path)._extract_metadata(LOCAL, str(path))

    assert metadata["replaygain_gain"] == -6.5
    assert "replaygain_peak" not in metadata
    assert metadata["replaygain_album_gain"] == pytest.approx(9.27, abs=0.01)
    assert metadata["replaygain_album_peak"] == pytest.approx(0.2297, abs=0.001)


def test_an_unmeasured_header_gives_no_replaygain(tmp_path):
    sv8 = tmp_path / "ladder.mpc"
    shutil.copyfile(LADDER, sv8)
    sv7 = tmp_path / "click.mpc"
    data = bytearray(CLICK.read_bytes())
    data[12:20] = bytes(8)
    sv7.write_bytes(bytes(data))

    for path in (sv8, sv7):
        metadata = _indexer(tmp_path)._extract_metadata(LOCAL, str(path))
        assert not any(key.startswith("replaygain") for key in metadata), path


def test_the_front_cover_wins_over_another_picture(tmp_path):
    front, other = _cover_png((200, 40, 0)), _cover_png((10, 20, 30))
    path = _musepack(
        tmp_path / "ladder.mpc",
        pictures={
            "Cover Art (Other)": b"other.png\0" + other,
            "Cover Art (Front)": b"front.png\0" + front,
        },
    )
    fi = _indexer(tmp_path)

    metadata = fi._extract_metadata(LOCAL, str(path))

    assert metadata["album_art"] == front
    assert "cover art (front)" not in metadata["raw_tags"]
    assert fi._embedded_art(LOCAL, str(path)) == front


def test_another_picture_is_the_cover_when_there_is_no_front(tmp_path):
    other = _cover_png((10, 20, 30))
    path = _musepack(
        tmp_path / "ladder.mpc",
        pictures={"Cover Art (Other)": b"other.png\0" + other},
    )

    assert _indexer(tmp_path)._extract_metadata(LOCAL, str(path))["album_art"] == other


@pytest.mark.parametrize("value", [b"front.png", b"front.png\0"])
def test_a_picture_item_that_holds_no_image_is_no_cover(tmp_path, value):
    path = _musepack(tmp_path / "ladder.mpc", pictures={"Cover Art (Front)": value})

    assert "album_art" not in _indexer(tmp_path)._extract_metadata(LOCAL, str(path))


def test_a_stream_version_the_renderer_cannot_play_stays_out_with_a_warning(
    tmp_path, caplog
):
    path = _sv5(tmp_path / "old.mpc")

    with caplog.at_level(logging.DEBUG, logger="indexer"):
        assert _indexer(tmp_path)._extract_metadata(LOCAL, str(path)) is None

    [record] = [r for r in caplog.records if r.name == "indexer"]
    assert record.levelno == logging.WARNING
    assert "SV5" in record.getMessage()


@pytest.mark.parametrize("name", ["t.MPC", "t.mp+", "t.mpp"])
def test_musepack_audio_is_not_analysed(name):
    assert (
        analysis_refusal(f"smb://nas/m/{name}")
        == "libsndfile cannot decode Musepack audio for analysis"
    )


@pytest.mark.asyncio
async def test_an_indexed_musepack_track_is_served_as_audio_x_musepack(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(mimetypes, "guess_type", lambda *_a, **_k: (None, None))
    music = tmp_path / "music"
    music.mkdir()
    path = _musepack(music / "03 Ladder.mpc")
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    track_id = (
        await FileIndexer(config, AsyncIndexerDb(config)).process_file(str(path))
    )["tracks"]
    module = LocalFilesInputModule(config, LocalFilesInputModuleDb(config))

    info = await module.get_content_info(track_id)
    [track] = await module.get_track_info([track_id])

    assert info.mime_type == "audio/x-musepack"
    assert info.local_path == str(path)
    assert (await track.source_retriever()).format == "audio/x-musepack"
