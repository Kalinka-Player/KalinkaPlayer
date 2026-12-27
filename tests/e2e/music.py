"""The music the end-to-end tests give the server: one album of short audio
files, written by the tests themselves, so nothing is downloaded."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile

from library_files import tag_as_settled

SOURCE = "localfiles"

ARTIST = "The Loopback Quartet"
ALBUM = "Songs for an Empty Room"
TITLES = ("First Light", "Second Wind", "Third Rail")
TRACK_SECONDS = 100 if os.getenv("KALINKA_SEEK_RAPID") else 60
SAMPLE_RATE = 44100


@dataclass(frozen=True)
class LibraryTrack:
    """A planted file, and the id the library gave it."""

    title: str
    entity_id: str
    path: Path

    @property
    def content_path(self) -> str:
        return f"/content/{SOURCE}/{self.entity_id.rsplit(':', 1)[1]}"


def track_path(music_dir: Path, number: int, title: str) -> Path:
    ext = "dsf" if os.getenv("KALINKA_SEEK_DSD") else "flac"
    return music_dir / ARTIST / ALBUM / f"{number:02d} {title}.{ext}"


def _dsd_track(path, levels, title, number):
    from mutagen.dsf import DSF
    from mutagen.id3 import TALB, TIT2, TPE1, TPE2, TRCK

    from benchmarks.continuous_album import dsf

    # Each extra one in a sixteen-bit period adds 1/8 at unity gain.
    channel = b"".join(((1 << (8 + level)) - 1).to_bytes(2, "little") * 176400 for level in levels)
    dsf(path, [channel, channel])
    audio = DSF(path)
    audio.add_tags()
    for frame, text in (
        (TALB, ALBUM),
        (TIT2, title),
        (TPE1, ARTIST),
        (TPE2, ARTIST),
        (TRCK, str(number)),
    ):
        audio.tags.add(frame(encoding=3, text=[text]))
    audio.save()
    past = time.time() - 7200
    os.utime(path, (past, past))


def plant_album(music_dir: Path) -> None:
    levels = [0] * TRACK_SECONDS
    if os.getenv("KALINKA_SEEK_TRACE"):
        levels = [1] * TRACK_SECONDS
        for level, target in enumerate((12, 37, 65, 90), 2):
            if target < TRACK_SECONDS:
                levels[target - 1 : target + 4] = [level] * 5
    for number, title in enumerate(TITLES, start=1):
        path = track_path(music_dir, number, title)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".dsf":
            _dsd_track(path, levels, title, number)
        else:
            mono = np.repeat(np.array(levels, dtype="int16") * 4096, SAMPLE_RATE)
            soundfile.write(str(path), np.column_stack((mono, mono)), SAMPLE_RATE, format="FLAC")
            tag_as_settled(path, artist=ARTIST, album=ALBUM, title=title, number=number)
