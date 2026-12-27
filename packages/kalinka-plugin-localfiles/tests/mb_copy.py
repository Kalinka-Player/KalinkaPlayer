"""Builds a small local MusicBrainz copy, as the published one is laid out."""

import itertools
import sqlite3
import uuid

import zstandard

_DICTIONARY = b"a stand-in for the dictionary trained on real release groups"

_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value);
CREATE TABLE rg(id INTEGER PRIMARY KEY, data BLOB);
CREATE TABLE rel(k INTEGER PRIMARY KEY, rg INT);
CREATE TABLE artist(id INTEGER PRIMARY KEY, gid BLOB, name TEXT, sort TEXT,
                    area INT, aliases TEXT, rank INT);
CREATE INDEX artist_gid ON artist(substr(gid, 1, 6));
CREATE TABLE credit(id INTEGER PRIMARY KEY, name TEXT, artists TEXT);
CREATE TABLE area(id INTEGER PRIMARY KEY, name TEXT, code TEXT);
CREATE TABLE language(id INTEGER PRIMARY KEY, code TEXT);
CREATE TABLE genre(id INTEGER PRIMARY KEY, name TEXT);
CREATE VIRTUAL TABLE album_fts USING fts5(title, artist, content='',
    detail=column, columnsize=0, tokenize="unicode61 remove_diacritics 2");
CREATE VIRTUAL TABLE artist_fts USING fts5(name, content='', detail=none,
    columnsize=0, tokenize="unicode61 remove_diacritics 2");
INSERT INTO area VALUES (1, 'United Kingdom', 'GB');
INSERT INTO language VALUES (1, 'eng');
INSERT INTO genre VALUES (200, 'rock'), (300, 'jazz');
"""


def mbid(number):
    """The id every entity numbered ``number`` goes by in these tests."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, str(number)))


def _varint(out, number):
    while number > 127:
        out.append(number & 127 | 128)
        number >>= 7
    out.append(number)


def _signed(out, number):
    _varint(out, number * 2 if number >= 0 else -number * 2 - 1)


def _text(out, text):
    data = text.encode()
    _varint(out, len(data))
    out += data


class CopyBuilder:
    """Writes a copy at ``path``; ``close`` it before opening the mirror."""

    def __init__(self, path, format=1, version="2026-12-16"):
        self.path = path
        self._db = sqlite3.connect(path)
        self._db.executescript(_SCHEMA)
        self._db.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [("version", version), ("format", format), ("dictionary", _DICTIONARY)],
        )
        self._names = {}
        self._groups = itertools.count(1)

    def close(self):
        self._db.commit()
        self._db.close()

    def genre(self, number, name):
        self._db.execute("INSERT INTO genre VALUES (?, ?)", (number, name))

    def damage_records(self):
        """Cut the end off every release group's record."""
        self._db.execute("UPDATE rg SET data = substr(data, 1, length(data) - 9)")

    def artist(self, number, name, aliases=(), rank=1, sort=None):
        """Add an artist; returns the credit of that artist alone."""
        self._db.execute(
            "INSERT INTO artist VALUES (?, ?, ?, ?, 1, ?, ?)",
            (
                number,
                uuid.UUID(mbid(number)).bytes,
                name,
                sort,
                "\n".join(aliases) or None,
                rank,
            ),
        )
        self._db.execute(
            "INSERT INTO artist_fts(rowid, name) VALUES (?, ?)",
            (number, " ".join([name, sort or "", *aliases])),
        )
        self._names[number * 2] = name
        return number * 2

    def credit(self, number, name, *artists):
        """Add a joint credit of ``artists``, each one's own credit."""
        self._db.execute(
            "INSERT INTO credit VALUES (?, ?, ?)",
            (number, name, " ".join(str(a // 2) for a in artists)),
        )
        self._names[number * 2 + 1] = " ".join(
            [name, *(self._names[a] for a in artists)]
        )
        return number * 2 + 1

    def group(self, number, title, credit, releases, genres=()):
        """Add a release group. A release is a dict: ``number``, ``tracks`` of
        (medium, position, recording number, title, seconds[, credit]), and
        optionally ``title``, ``status``, ``date``, ``front``."""
        head, body = bytearray(), bytearray()
        _varint(body, 1)
        _varint(body, 0)
        for value in (len(genres), *genres):
            _varint(body, value)
        _text(body, title)
        _varint(body, credit)
        _varint(body, len(releases))
        recordings, slots, offsets, last = {}, bytearray(), bytearray(), -1
        for release in releases:
            name = release.get("title", title)
            _varint(
                body,
                release.get("status", 1) << 3
                | (name == title) << 2
                | 1 << 1
                | release.get("front", False),
            )
            if name != title:
                _text(body, name)
            year, month, day = (*release.get("date", ()), 0, 0, 0)[:3]
            for value in (1, year, month * 100 + day, 1):
                _varint(body, value)
            for medium, tracks in itertools.groupby(
                release["tracks"], key=lambda t: t[0]
            ):
                tracks = list(tracks)
                _varint(slots, medium + 1)
                _varint(slots, len(tracks))
                previous = 0
                for _, position, recording, track, seconds, *by in tracks:
                    index, first = recordings.setdefault(
                        recording,
                        (len(recordings), (track, seconds, by[0] if by else credit)),
                    )
                    _signed(slots, position - previous - 1)
                    _signed(slots, index - last - 1)
                    _signed(offsets, seconds - first[1])
                    previous, last = position, index
            _varint(slots, 0)
        _varint(body, len(recordings))
        body += slots + offsets
        kept = [first for _, first in recordings.values()]
        for _, seconds, _ in kept:
            _varint(body, seconds)
        for _, _, by in kept:
            _varint(body, 0 if by == credit else by + 1)
        body += "\0".join(track for track, _, _ in kept).encode()

        _varint(head, len(releases))
        _varint(head, len(recordings))
        for entity in (number, *(r["number"] for r in releases), *recordings):
            head += uuid.UUID(mbid(entity)).bytes
        packed = zstandard.ZstdCompressor(
            dict_data=zstandard.ZstdCompressionDict(_DICTIONARY),
            write_content_size=False,
        ).compress(bytes(body))
        row = next(self._groups)
        self._db.execute("INSERT INTO rg VALUES (?, ?)", (row, bytes(head) + packed))
        self._db.executemany(
            "INSERT INTO rel VALUES (?, ?)",
            [
                (int.from_bytes(uuid.UUID(mbid(r["number"])).bytes[:6], "big"), row)
                for r in releases
            ],
        )
        titles = {title, *(r.get("title", title) for r in releases)}
        self._db.execute(
            "INSERT INTO album_fts(rowid, title, artist) VALUES (?, ?, ?)",
            (row, " ".join(sorted(titles)), self._names[credit]),
        )
