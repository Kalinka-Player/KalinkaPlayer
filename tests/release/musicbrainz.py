"""The local copy of MusicBrainz a streamer under test is offered: laid out as
the published one, small, and knowing exactly the test's own music."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Optional

from mutagen.easyid3 import EasyID3
from mutagen.mp3 import MP3

import library
from mb_copy import CopyBuilder, mbid
from mb_published import write_publication

SNAPSHOT_REPO = "Kalinka-Player/musicbrainz-snapshot"
#: No published copy is this old, so what a streamer says it uses tells which it got.
VERSION = "2000-01-01"
#: Where a streamer keeps the copy it downloaded.
ON_BOX = "/var/lib/kalinka/musicbrainz.db"
#: What the copy calls the albums whose files name no genre.
GENRE = "classical"

_GENRE_NUMBER = 900
_ADDRESS = f"https://github.com/{SNAPSHOT_REPO}/releases/download/{VERSION}"
_RELEASES_FROM, _RECORDINGS_FROM = 2000, 3000


class _Track(NamedTuple):
    disc: int
    number: int
    title: str
    artist: str
    seconds: int


@dataclass(frozen=True)
class _Album:
    title: str
    artist: str
    year: int
    tracks: tuple[_Track, ...]
    names_genre: bool = True


@dataclass(frozen=True)
class MusicBrainzCopy:
    """The copy as it is published, and the ids it knows the test's music by."""

    folder: Path
    artist_ids: dict[str, str]
    release_ids: dict[str, str]
    #: By the titles of the album and the track.
    recording_ids: dict[tuple[str, str], str]

    @property
    def parts(self) -> set[str]:
        return {path.name for path in self.folder.iterdir() if path.suffix != ".json"}

    def file(self, name: str) -> Path:
        """What is published under ``name``, the manifest under that of any format."""
        path = self.folder / ("manifest.json" if name.startswith("manifest-v") else name)
        if path.parent != self.folder or not path.is_file():
            raise FileNotFoundError(f"the test's MusicBrainz copy has no {name}")
        return path


def publish_copy(folder: Path, music: Path, share: Path) -> MusicBrainzCopy:
    """Write a copy that knows the library in ``music`` and ``share`` to
    ``folder``, replacing what was there."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    albums = _albums(music, share)
    names = sorted({name for album in albums for name in (album.artist, *(track.artist for track in album.tracks))})
    whole = folder.with_name(f"{folder.name}.db")
    whole.unlink(missing_ok=True)
    builder = CopyBuilder(whole, version=VERSION)
    builder.genre(_GENRE_NUMBER, GENRE)
    credits = {name: builder.artist(number, name) for number, name in enumerate(names, start=1)}
    recordings = {(album.title, track.title): number for number, (album, track) in enumerate(
        ((album, track) for album in albums for track in album.tracks), start=_RECORDINGS_FROM)}
    for number, album in enumerate(albums, start=1):
        builder.group(
            number + _RELEASES_FROM // 2, album.title, credits[album.artist],
            [{"number": number + _RELEASES_FROM, "date": (album.year,),
              "tracks": [(track.disc, track.number, recordings[album.title, track.title], track.title, track.seconds,
                          credits[track.artist]) for track in album.tracks]}],
            genres=() if album.names_genre else (_GENRE_NUMBER,),
        )
    builder.close()
    write_publication(folder, _ADDRESS, whole.read_bytes(), version=VERSION)
    whole.unlink()
    return MusicBrainzCopy(
        folder,
        {name: mbid(number) for number, name in enumerate(names, start=1)},
        {album.title: mbid(number + _RELEASES_FROM) for number, album in enumerate(albums, start=1)},
        {titles: mbid(number) for titles, number in recordings.items()},
    )


def _albums(music: Path, share: Path) -> list[_Album]:
    made: dict[str, list[library.Tone]] = {}
    for tone in library.TONES:
        made.setdefault(tone.album, []).append(tone)
    albums = [
        _Album(title, tones[0].album_artist, tones[0].year,
               tuple(_Track(tone.disc or 1, tone.number, tone.title, tone.artist, library.TRACK_SECONDS) for tone in tones))
        for title, tones in made.items()
    ]
    albums.append(_Album(
        library.CUE_ALBUM, library.CUE_ARTIST, library.CUE_YEAR,
        tuple(_Track(1, number, title, library.CUE_ARTIST, library.CUE_TRACK_SECONDS)
              for number, title in enumerate(library.CUE_TITLES, start=1)),
    ))
    for recorded, root in ((library.LOCAL_RECORDINGS, music), (library.SHARED_RECORDINGS, share)):
        albums.append(_recorded_album([root / recorded.folder / r.planted_name for r in recorded.recordings]))
    return albums


def _recorded_album(files: list[Path]) -> _Album:
    """The album as its files' own tags have it."""
    tags = [EasyID3(file) for file in files]

    def said(tag: EasyID3, name: str) -> Optional[str]:
        return tag.get(name, [None])[0]

    return _Album(
        said(tags[0], "album"), said(tags[0], "albumartist"), int(said(tags[0], "date")[:4]),
        tuple(_Track(1, number, said(tag, "title"), said(tag, "artist"), round(MP3(file).info.length))
              for number, (file, tag) in enumerate(zip(files, tags), start=1)),
        names_genre=any(said(tag, "genre") for tag in tags),
    )
