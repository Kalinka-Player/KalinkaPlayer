"""The music the end-to-end tests give the server: one album of short FLAC
files, written by the tests themselves, so nothing is downloaded."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile

from library_files import tag_as_settled

SOURCE = "localfiles"

ARTIST = "The Loopback Quartet"
ALBUM = "Songs for an Empty Room"
TITLES = ("First Light", "Second Wind", "Third Rail")
TRACK_SECONDS = 60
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
    return music_dir / ARTIST / ALBUM / f"{number:02d} {title}.flac"


def plant_album(music_dir: Path) -> None:
    silence = np.zeros((TRACK_SECONDS * SAMPLE_RATE, 2), dtype="int16")
    for number, title in enumerate(TITLES, start=1):
        path = track_path(music_dir, number, title)
        path.parent.mkdir(parents=True, exist_ok=True)
        soundfile.write(str(path), silence, SAMPLE_RATE, format="FLAC")
        tag_as_settled(path, artist=ARTIST, album=ALBUM, title=title, number=number)
