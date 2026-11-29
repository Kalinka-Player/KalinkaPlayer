"""What a scan reads once that it would otherwise read for every file: a
folder's cue sheets, a picture's ends, and a file's Vorbis comments."""

import numpy as np
import soundfile as sf
from mutagen.flac import FLAC

from kalinka_plugin_localfiles.indexer.cue import CueSheets
from kalinka_plugin_localfiles.indexer.indexer import _comment_lists
from kalinka_plugin_localfiles.storage.local import LocalStorage
from kalinka_plugin_localfiles.utils.artwork_store import picture_digest

_CUE = 'PERFORMER "P"\nTITLE "Disc"\nFILE "{name}" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'


class _CountingStorage(LocalStorage):
    def __init__(self):
        super().__init__()
        self.listed = []

    def listdir(self, path):
        self.listed.append(path)
        return super().listdir(path)


def test_a_folder_is_listed_once_for_all_its_files(tmp_path):
    for n in (1, 2, 3):
        (tmp_path / f"{n}.flac").write_bytes(b"")
    (tmp_path / "disc.cue").write_text(_CUE.format(name="2.flac"))
    storage = _CountingStorage()
    sheets = CueSheets()

    found = [sheets.find_for(storage, str(tmp_path / f"{n}.flac")) for n in (1, 2, 3)]

    assert found == [None, str(tmp_path / "disc.cue"), None]
    assert storage.listed == [str(tmp_path)]


def test_a_sheet_is_parsed_once(tmp_path):
    (tmp_path / "disc.cue").write_text(_CUE.format(name="1.flac"))
    sheets = CueSheets()
    storage = LocalStorage()
    cue = str(tmp_path / "disc.cue")
    assert sheets.parse(storage, cue) is sheets.parse(storage, cue)


def test_pictures_that_differ_are_named_apart():
    picture = bytes(range(256)) * 1024
    assert picture_digest(picture) == picture_digest(bytes(picture))
    assert picture_digest(picture) != picture_digest(picture[:-1] + b"\0")
    assert picture_digest(picture) != picture_digest(picture + b"\0")
    small = b"\xff\xd8 small \xff\xd9"
    assert picture_digest(small) != picture_digest(small.replace(b"small", b"Small"))


def test_comments_keep_every_value_of_a_key_in_order(tmp_path):
    path = tmp_path / "a.flac"
    sf.write(str(path), np.zeros(2205, dtype="float32"), 44100, format="FLAC")
    audio = FLAC(str(path))
    audio["ARTIST"] = ["One", "Two"]
    audio["title"] = "T"
    audio.save()

    lists = _comment_lists(FLAC(str(path)))

    assert lists["artist"] == ["One", "Two"]
    assert lists["title"] == ["T"]
