"""A local copy of MusicBrainz: one read-only SQLite file.

Answers what the web service is asked for matching, in the shapes
musicbrainzngs parses its replies into. An album's tags are its genres, those
given to any of its releases included.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import math
import re
import sqlite3
import unicodedata
import uuid
from collections import Counter
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

import zstandard

from ..input_module_db import fold_for_match
from .mb_snapshot import SNAPSHOT_FORMAT, Release, ReleaseGroup, Track, decode_group

logger = logging.getLogger(__name__.split(".")[-1])

_WORD_RE = re.compile(r"[^\W_]+")

_OFFICIAL = 1

#: Index matches read for one search. They come oldest entry first, so a cut
#: may lose the best: only the names no search can tell apart run over these.
_MAX_ARTISTS = 2000
_MAX_GROUPS = 5000
#: The same for a title by just anyone, where a match says little.
_MAX_GROUPS_BY_ANYONE = 100

#: Releases one search returns.
_MAX_RELEASES = 500

_COMPILATIONS = "Various Artists"

#: What an artist known by a wanted alias scores against one of that name.
_ALIAS_FIT = 0.95

#: How far a name counts against the size of the artist's catalogue, which only
#: settles which of several equally good names is meant.
_NAME_WEIGHT = 1000


class DamagedRecord(Exception):
    """A record is not what was written."""


class _Credit(NamedTuple):
    name: str
    artists: Tuple[str, ...]


def _words(text: str) -> List[str]:
    """``text`` as the index splits it, which keeps Cyrillic й and ё whole."""
    return _WORD_RE.findall(unicodedata.normalize("NFC", text))


def _folded(text: str) -> List[str]:
    return _WORD_RE.findall(fold_for_match(text.replace("&", " and ")))


def _fit(wanted: List[str], name: str) -> float:
    """How well ``name`` answers to the wanted words: 1.0 when it has no
    others, less the more it adds, 0.0 when it lacks one. The square root
    keeps one more word in a long title from costing it the match."""
    words = _folded(name)
    if not wanted or Counter(wanted) - Counter(words):
        return 0.0
    return min(1.0, math.sqrt(len(wanted) / len(words)))


def _match(words: List[str], column: str = "") -> str:
    """The index query for all of ``words``. "And" is left out, as the names
    it is indexed from may write it "&"."""
    prefix = f"{column}:" if column else ""
    telling = [word for word in words if word.lower() != "and"] or words
    return " AND ".join(f'{prefix}"{word}"' for word in telling)


def _uuid(mbid: str) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(mbid)
    except ValueError:
        return None


def _length(track: Track) -> Optional[str]:
    return str(track.length_s * 1000) if track.length_s else None


def _scored(items: List[Tuple[float, Dict]]) -> List[Dict]:
    """The items best first, scored as the search server does: against the
    best of them, which gets 100."""
    if not items:
        return []
    ranked = sorted(items, key=lambda item: -item[0])
    best = ranked[0][0]
    return [
        {**item, "ext:score": str(round(100 * value / best))} for value, item in ranked
    ]


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(
        f"{path.absolute().as_uri()}?mode=ro", uri=True, check_same_thread=False
    )


class MusicBrainzMirror:
    """The copy at ``path``. Not thread-safe: one thread at a time may ask.

    @raise ValueError When the file is not a copy this version reads.
    @raise sqlite3.Error When it is not a readable database.
    """

    def __init__(self, path: Path) -> None:
        self._db = _connect(path)
        meta = dict(self._db.execute("SELECT key, value FROM meta"))
        if meta.get("format") != SNAPSHOT_FORMAT:
            raise ValueError(f"unsupported format {meta.get('format')!r}")
        #: The day it was made, as an ISO date.
        self.version = str(meta["version"])
        decompressor = zstandard.ZstdDecompressor(
            dict_data=zstandard.ZstdCompressionDict(meta["dictionary"])
        )
        self._decompress = lambda data: decompressor.decompressobj().decompress(data)
        self._group = functools.lru_cache(maxsize=16)(self._read_group)
        self._credit = functools.lru_cache(maxsize=4096)(self._read_credit)

    def close(self) -> None:
        self._db.close()

    def search_artists(self, name: str) -> List[Dict]:
        """Artists whose names and aliases hold every word of ``name``, those
        with the larger catalogue first among equally good names."""
        wanted = _folded(name)
        if not wanted:
            return []
        rows = self._db.execute(
            f"SELECT {self._ARTIST_COLUMNS}, a.rank FROM artist_fts f "
            "JOIN artist a ON a.id = f.rowid LEFT JOIN area r ON r.id = a.area "
            "WHERE artist_fts MATCH ? LIMIT ?",
            (_match(_words(name)), _MAX_ARTISTS),
        )
        found = []
        for *columns, rank in rows:
            artist = self._artist(columns)
            fit = max(
                _fit(wanted, artist["name"]),
                _fit(wanted, artist["sort-name"]),
                *(
                    _ALIAS_FIT * _fit(wanted, alias["alias"])
                    for alias in artist["alias-list"]
                ),
            )
            if fit:
                found.append((fit * _NAME_WEIGHT + rank, artist))
        return _scored(found)[:20]

    def artist(self, mbid: str) -> Optional[Dict]:
        wanted = _uuid(mbid)
        if wanted is None:
            return None
        row = self._db.execute(
            f"SELECT {self._ARTIST_COLUMNS} FROM artist a "
            "LEFT JOIN area r ON r.id = a.area "
            "WHERE substr(a.gid, 1, 6) = ? AND a.gid = ?",
            (wanted.bytes[:6], wanted.bytes),
        ).fetchone()
        return self._artist(row) if row else None

    def search_releases(self, title: str, artist: str) -> List[Dict]:
        """Every pressing whose title and credited artists hold the words
        asked for. Equally good ones alternate between their albums, so a
        much-reissued one does not crowd another out."""
        wanted_title, wanted_artist = _folded(title), _folded(artist)
        found = []
        for row in self._matching(title, artist):
            group = self._read_group(row, with_tracks=False)
            pressings = sorted(
                group.releases,
                key=lambda r: (r.status != _OFFICIAL, not r.has_front, r.date or "9"),
            )
            for turn, release in enumerate(pressings):
                fit = _fit(wanted_title, release.title)
                if fit:
                    fit *= self._credit_fit(wanted_artist, release.credit)
                if fit:
                    found.append((-fit, turn, row, release.id))
        found.sort(key=lambda item: item[:2])
        del found[_MAX_RELEASES:]
        groups = {row: self._read_group(row) for row in {item[2] for item in found}}
        return _scored(
            [(-fit, self._summary(groups[row], id)) for fit, _, row, id in found]
        )

    def release(self, mbid: str) -> Optional[Dict]:
        wanted = _uuid(mbid)
        if wanted is None:
            return None
        row = self._db.execute(
            "SELECT rg FROM rel WHERE k = ?", (int.from_bytes(wanted.bytes[:6], "big"),)
        ).fetchone()
        if row is None:
            return None
        group = self._group(row[0])
        for release in group.releases:
            if release.id == str(wanted):
                return self._detail(group, release)
        return None

    def search_recordings(self, title: str, artist: str, release: str) -> List[Dict]:
        """Recordings of ``title`` by ``artist`` on a release of that title:
        the artist's own, else a compilation, else anyone's."""
        for credited in (artist, _COMPILATIONS, ""):
            rows = self._matching(release, credited)
            found = self._recordings(title, artist, release, rows)
            if found:
                return found
        return []

    def _recordings(
        self, title: str, artist: str, release: str, rows: List[int]
    ) -> List[Dict]:
        wanted_title, wanted_artist = _folded(title), _folded(artist)
        wanted_release = _folded(release)
        found: Dict[str, Tuple[float, Dict]] = {}
        for row in rows:
            outline = self._read_group(row, with_tracks=False)
            named = {r.id for r in outline.releases if _fit(wanted_release, r.title)}
            for candidate in self._group(row).releases if named else ():
                if candidate.id not in named:
                    continue
                for track in candidate.tracks:
                    if track.recording_id in found:
                        continue
                    fit = _fit(wanted_title, track.title)
                    if fit:
                        fit *= self._credit_fit(wanted_artist, track.credit)
                    if fit:
                        found[track.recording_id] = (
                            fit,
                            {
                                "id": track.recording_id,
                                "title": track.title,
                                "length": _length(track),
                            },
                        )
        return _scored(list(found.values()))[:20]

    def _matching(self, title: str, artist: str) -> List[int]:
        """The release groups whose titles and artists hold the words asked
        for; any artist's when ``artist`` is empty."""
        title_words, artist_words = _words(title), _words(artist)
        if not title_words or (artist and not artist_words):
            return []
        query = _match(title_words, "title")
        if artist_words:
            query += " AND " + _match(artist_words, "artist")
        rows = self._db.execute(
            "SELECT rowid FROM album_fts WHERE album_fts MATCH ? LIMIT ?",
            (query, _MAX_GROUPS if artist else _MAX_GROUPS_BY_ANYONE),
        )
        return [row for (row,) in rows]

    def _credit_fit(self, wanted: List[str], reference: int) -> float:
        credit = self._credit(reference)
        return max(_fit(wanted, name) for name in (credit.name, *credit.artists))

    def _read_group(self, row: int, with_tracks: bool = True) -> ReleaseGroup:
        (record,) = self._db.execute(
            "SELECT data FROM rg WHERE id = ?", (row,)
        ).fetchone()
        try:
            return decode_group(record, self._decompress, with_tracks)
        except (zstandard.ZstdError, IndexError, ValueError) as e:
            raise DamagedRecord(f"release group {row} cannot be read: {e}") from e

    def _read_credit(self, reference: int) -> _Credit:
        """A reference is an artist's id doubled when the credit is that
        artist under their own name, else a credit's id doubled plus one."""
        if not reference & 1:
            name = self._artist_name(reference >> 1)
            return _Credit(name, (name,))
        name, artists = self._db.execute(
            "SELECT name, artists FROM credit WHERE id = ?", (reference >> 1,)
        ).fetchone()
        return _Credit(name, tuple(self._artist_name(int(a)) for a in artists.split()))

    def _artist_name(self, artist: int) -> str:
        return self._db.execute(
            "SELECT name FROM artist WHERE id = ?", (artist,)
        ).fetchone()[0]

    def _genre(self, genre: int) -> str:
        return self._db.execute(
            "SELECT name FROM genre WHERE id = ?", (genre,)
        ).fetchone()[0]

    _ARTIST_COLUMNS = "a.gid, a.name, a.sort, a.aliases, r.name, r.code"

    @staticmethod
    def _artist(row) -> Dict:
        gid, name, sort_name, aliases, area, country = row
        artist = {
            "id": str(uuid.UUID(bytes=gid)),
            "name": name,
            "sort-name": sort_name or name,
            "alias-list": [{"alias": a} for a in (aliases or "").split("\n") if a],
        }
        if area:
            artist["area"] = {"name": area}
        if country:
            artist["country"] = country
        return artist

    @staticmethod
    def _summary(group: ReleaseGroup, release_id: str) -> Dict:
        release = next(r for r in group.releases if r.id == release_id)
        return {
            "id": release.id,
            "title": release.title,
            "release-group": {"id": group.id},
            "medium-track-count": sum(1 for t in release.tracks if t.position),
        }

    def _detail(self, group: ReleaseGroup, release: Release) -> Dict:
        dates = [r.date for r in group.releases if r.date]
        media: Dict[int, List[Dict]] = {}
        for track in release.tracks:
            # The web service lists a pregap track, position 0, apart.
            if not track.position:
                continue
            length = _length(track)
            media.setdefault(track.medium, []).append(
                {
                    "position": str(track.position),
                    "length": length,
                    "recording": {
                        "id": track.recording_id,
                        "title": track.title,
                        "length": length,
                    },
                }
            )
        detail = {
            "id": release.id,
            "title": release.title,
            "artist-credit-phrase": self._credit(release.credit).name,
            "cover-art-archive": {"front": "true" if release.has_front else "false"},
            "tag-list": [{"name": self._genre(genre)} for genre in group.genres],
            "release-group": {"id": group.id, "title": group.title},
            "medium-list": [
                {"position": str(position), "track-list": tracks}
                for position, tracks in media.items()
            ],
        }
        if release.date:
            detail["date"] = release.date
        if dates:
            detail["release-group"]["first-release-date"] = min(dates)
        language = self._db.execute(
            "SELECT code FROM language WHERE id = ?", (release.language,)
        ).fetchone()
        if language:
            detail["text-representation"] = {"language": language[0]}
        return detail


#: SQLite's primary result codes for a file that is not what was written, and
#: for one that cannot be read at the moment.
_DAMAGED = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
_UNREADABLE = _DAMAGED | {sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN}


def _failed_with(error: Exception, codes: Set[int]) -> bool:
    if isinstance(error, DamagedRecord):
        return True
    return getattr(error, "sqlite_errorcode", 0) & 0xFF in codes


def is_damage(error: Exception) -> bool:
    """Whether a lookup failed because the copy is not what was downloaded."""
    return _failed_with(error, _DAMAGED)


def is_unreadable(error: Exception) -> bool:
    """Whether a lookup failed for a reason the next one will fail for too."""
    return _failed_with(error, _UNREADABLE)


def open_mirror(path: Path) -> Optional[MusicBrainzMirror]:
    """The copy at ``path``, None when there is none this version reads."""
    try:
        return MusicBrainzMirror(path) if path.is_file() else None
    except (OSError, sqlite3.Error, ValueError, KeyError, zstandard.ZstdError) as e:
        logger.warning("The local MusicBrainz copy %s cannot be used: %s", path, e)
        return None


def holds_copy(path: Path) -> bool:
    """Whether the file is a copy of MusicBrainz, in whatever format."""
    try:
        with contextlib.closing(_connect(path)) as db:
            query = "SELECT COUNT(*) FROM meta WHERE key IN ('format', 'dictionary')"
            return db.execute(query).fetchone()[0] == 2
    except sqlite3.Error:
        return False
