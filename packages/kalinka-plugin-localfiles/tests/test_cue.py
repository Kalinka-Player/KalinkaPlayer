#!/usr/bin/env python3
"""CUE-sheet parsing: disc + per-track metadata, encoding robustness, and
sibling-cue discovery. Modelled on a real single-file CD rip (Roxy Music -
Avalon) whose .cue is UTF-16.
"""

import errno
import io
import struct

import pytest

from kalinka_plugin_localfiles.cue_audio import CueSegment, CueWave
from kalinka_plugin_localfiles.indexer.cue import CueSheetRefused, find_cue_for, parse_cue
from kalinka_plugin_localfiles.storage.local import LocalStorage

LOCAL = LocalStorage()

CUE = """REM GENRE "Pop Rock, Synth-pop"
REM DATE "1982"
REM COMMENT "EG - EGHP 50, UK, Vinyl, LP, Album"
PERFORMER "Roxy Music"
TITLE "Avalon"
FILE "1982 - Roxy Music - Avalon.flac" WAVE
  TRACK 01 AUDIO
    TITLE "More Than This"
    PERFORMER "Roxy Music"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "The Space Between"
    PERFORMER "Roxy Music"
    INDEX 00 04:28:00
    INDEX 01 04:30:00
  TRACK 03 AUDIO
    TITLE "Avalon"
    PERFORMER "Roxy Music"
    INDEX 01 08:58:00
"""


def _write(path, text, encoding):
    path.write_bytes(text.encode(encoding))
    return str(path)


def test_disc_level_metadata(tmp_path):
    p = _write(tmp_path / "a.cue", CUE, "utf-8")
    sheet = parse_cue(LOCAL, p)
    assert sheet.performer == "Roxy Music"
    assert sheet.title == "Avalon"
    assert sheet.genre == "Pop Rock, Synth-pop"
    assert sheet.date == "1982"


def test_per_track_titles_and_offsets(tmp_path):
    p = _write(tmp_path / "a.cue", CUE, "utf-8")
    tracks = parse_cue(LOCAL, p).files[0].tracks
    assert [t.number for t in tracks] == [1, 2, 3]
    assert [t.title for t in tracks] == [
        "More Than This",
        "The Space Between",
        "Avalon",
    ]
    # INDEX 01 is the start; INDEX 00 pre-gap is ignored.
    assert tracks[0].start_seconds == 0.0
    assert tracks[1].start_seconds == 4 * 60 + 30
    assert tracks[2].start_seconds == 8 * 60 + 58


def test_utf16_encoding(tmp_path):
    # The real Avalon.cue is UTF-16; decoding must not fall back to mojibake.
    p = _write(tmp_path / "a.cue", CUE, "utf-16")
    sheet = parse_cue(LOCAL, p)
    assert sheet.performer == "Roxy Music"
    assert sheet.files[0].tracks[1].title == "The Space Between"


def test_cyrillic_cp1251(tmp_path):
    cyr = 'PERFORMER "Кино"\nTITLE "Группа крови"\nFILE "x.flac" WAVE\n' \
          '  TRACK 01 AUDIO\n    TITLE "Война"\n    INDEX 01 00:00:00\n'
    p = _write(tmp_path / "a.cue", cyr, "cp1251")
    sheet = parse_cue(LOCAL, p)
    assert sheet.performer == "Кино"
    assert sheet.files[0].tracks[0].title == "Война"


def test_tracks_for_single_file(tmp_path):
    p = _write(tmp_path / "a.cue", CUE, "utf-8")
    sheet = parse_cue(LOCAL, p)
    # Exact filename match and the single-file implicit match both work.
    assert len(sheet.tracks_for("1982 - Roxy Music - Avalon.flac")) == 3
    assert len(sheet.tracks_for("anything-else.flac")) == 3


GAPS_APPENDED_CUE = """PERFORMER "Roxy Music"
TITLE "Avalon"
FILE "01 - More Than This.flac" WAVE
  TRACK 01 AUDIO
    TITLE "More Than This"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "The Space Between"
    INDEX 00 04:28:00
FILE "02 - The Space Between.flac" WAVE
    INDEX 01 00:00:00
  TRACK 03 AUDIO
    TITLE "Avalon"
    INDEX 00 04:30:00
FILE "03 - Avalon.flac" WAVE
    INDEX 01 00:00:00
"""

GAPS_PREPENDED_CUE = """PERFORMER "Roxy Music"
TITLE "Avalon"
FILE "01 - More Than This.flac" WAVE
  TRACK 01 AUDIO
    TITLE "More Than This"
    INDEX 01 00:00:00
FILE "02 - The Space Between.flac" WAVE
  TRACK 02 AUDIO
    TITLE "The Space Between"
    INDEX 00 00:00:00
    INDEX 01 00:02:00
FILE "03 - Avalon.flac" WAVE
  TRACK 03 AUDIO
    TITLE "Avalon"
    INDEX 00 00:00:00
    INDEX 01 00:02:00
"""

GAPS_PREPENDED_TRACK_FIRST_CUE = """PERFORMER "Roxy Music"
TITLE "Avalon"
FILE "01 - More Than This.flac" WAVE
  TRACK 01 AUDIO
    TITLE "More Than This"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "The Space Between"
FILE "02 - The Space Between.flac" WAVE
    INDEX 00 00:00:00
    INDEX 01 00:02:00
  TRACK 03 AUDIO
    TITLE "Avalon"
FILE "03 - Avalon.flac" WAVE
    INDEX 00 00:00:00
    INDEX 01 00:02:00
"""


@pytest.mark.parametrize(
    ("sheet", "indexes"),
    [
        (GAPS_APPENDED_CUE, [(None, 0), (None, 0), (None, 0)]),
        (GAPS_PREPENDED_CUE, [(None, 0), (0, 150), (0, 150)]),
        (GAPS_PREPENDED_TRACK_FIRST_CUE, [(None, 0), (0, 150), (0, 150)]),
    ],
    ids=["gaps-appended", "gaps-prepended", "gaps-prepended-track-first"],
)
def test_each_file_of_a_per_track_rip_holds_its_whole_track(tmp_path, sheet, indexes):
    # A track's indexes may sit under a different FILE from its TRACK line; the
    # track belongs to the file its audio is in, in that file's timebase.
    p = _write(tmp_path / "a.cue", sheet, "utf-8")
    files = parse_cue(LOCAL, p).files
    assert [[t.number for t in f.tracks] for f in files] == [[1], [2], [3]]
    assert [f.tracks[0].title for f in files] == [
        "More Than This",
        "The Space Between",
        "Avalon",
    ]
    assert [(f.tracks[0].index00, f.tracks[0].index01) for f in files] == indexes
    assert all(f.segments(LOCAL, str(tmp_path / f.name)) == [] for f in files)


def test_no_tracks_returns_none(tmp_path):
    p = _write(tmp_path / "a.cue", 'PERFORMER "X"\nTITLE "Y"\n', "utf-8")
    assert parse_cue(LOCAL, p) is None


class _SheetRefused(LocalStorage):
    def open(self, path, *, read_ahead_bytes=None):
        if path.endswith("refused.cue"):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return super().open(path, read_ahead_bytes=read_ahead_bytes)


class _LoginRefused(_SheetRefused):
    def listdir(self, path):
        raise PermissionError("the server refused the login")


def test_a_sheet_the_storage_refuses_is_told_apart(tmp_path):
    p = _write(tmp_path / "refused.cue", CUE, "utf-8")
    with pytest.raises(CueSheetRefused):
        parse_cue(_SheetRefused(), p)


def test_a_refused_login_is_not_taken_for_a_refused_sheet(tmp_path):
    p = _write(tmp_path / "refused.cue", CUE, "utf-8")
    with pytest.raises(PermissionError, match="login") as raised:
        parse_cue(_LoginRefused(), p)
    assert not isinstance(raised.value, CueSheetRefused)


def test_a_refused_sheet_does_not_hide_the_one_that_names_the_file(tmp_path):
    audio = tmp_path / "1982 - Roxy Music - Avalon.flac"
    audio.write_bytes(b"x")
    _write(tmp_path / "a refused.cue", CUE, "utf-8")
    _write(tmp_path / "disc.cue", CUE, "utf-8")
    assert find_cue_for(_SheetRefused(), str(audio)) == str(tmp_path / "disc.cue")


def test_a_refused_sheet_may_be_the_one_that_names_the_file(tmp_path):
    audio = tmp_path / "1982 - Roxy Music - Avalon.flac"
    audio.write_bytes(b"x")
    _write(tmp_path / "a refused.cue", CUE, "utf-8")
    with pytest.raises(CueSheetRefused):
        find_cue_for(_SheetRefused(), str(audio))


def test_find_cue_same_stem(tmp_path):
    audio = tmp_path / "1982 - Roxy Music - Avalon.flac"
    audio.write_bytes(b"x")
    _write(tmp_path / "1982 - Roxy Music - Avalon.cue", CUE, "utf-8")
    assert find_cue_for(LOCAL, str(audio)) == str(
        tmp_path / "1982 - Roxy Music - Avalon.cue"
    )


def test_find_cue_by_file_reference(tmp_path):
    # Cue named differently from the audio, but its FILE line points at it.
    audio = tmp_path / "1982 - Roxy Music - Avalon.flac"
    audio.write_bytes(b"x")
    _write(tmp_path / "disc.cue", CUE, "utf-8")
    assert find_cue_for(LOCAL, str(audio)) == str(tmp_path / "disc.cue")


def test_find_cue_none_when_absent(tmp_path):
    audio = tmp_path / "track.flac"
    audio.write_bytes(b"x")
    assert find_cue_for(LOCAL, str(audio)) is None


@pytest.mark.parametrize(("bits", "sample"), [(16, b"\x34\xfe"), (24, b"\x56\x34\xfe")])
def test_mono_cue_packs_valid_bits_and_pads_only_the_riff_chunk(bits, sample):
    segment = CueSegment(1, 4, 44100, 1, "int32")
    pcm = io.BytesIO(b"prev" + sample.rjust(4, b"\x00") * 3 + b"next")
    layout = segment.wave_layout(bits)
    with CueWave(segment, pcm, layout=layout) as wav:
        data = sample * 3
        padded = data + (b"\x00" if len(data) % 2 else b"")
        header = wav.read(44)
        assert struct.unpack_from("<I", header, 4)[0] == 36 + len(padded)
        assert struct.unpack_from("<I", header, 40)[0] == len(data)
        assert wav.read() == padded
        wav.seek(-1, 2)
        assert wav.read(2) == padded[-1:]
        assert pcm.tell() == 16
