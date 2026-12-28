"""The copy of MusicBrainz the test publishes: whole, and about the test's music."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
import zstandard

import library
import musicbrainz
from mb_copy import mbid


@pytest.fixture
def copy(tmp_path: Path, monkeypatch) -> musicbrainz.MusicBrainzCopy:
    recorded = iter(("On the streamer", "On the share"))
    monkeypatch.setattr(musicbrainz, "_recorded_album", lambda files: musicbrainz._Album(
        next(recorded), "A Pianist", 2012, (musicbrainz._Track(1, 1, "Aria", "A Pianist", 300),), names_genre=False))
    return musicbrainz.publish_copy(tmp_path / "musicbrainz", tmp_path / "music", tmp_path / "share")


def _joined(copy: musicbrainz.MusicBrainzCopy) -> bytes:
    manifest = json.loads(copy.file("manifest-v1.json").read_text())
    names = [part["url"].rsplit("/", 1)[1] for part in manifest["parts"]]
    assert len(names) > 1 and set(names) == copy.parts
    whole = b"".join(zstandard.ZstdDecompressor().decompress(copy.file(name).read_bytes()) for name in names)
    assert hashlib.sha256(whole).hexdigest() == manifest["sha256"]
    return whole


def test_the_published_parts_make_a_database_of_the_test_s_music(copy: musicbrainz.MusicBrainzCopy, tmp_path: Path):
    (tmp_path / "whole.db").write_bytes(_joined(copy))
    database = sqlite3.connect(tmp_path / "whole.db")
    assert dict(database.execute("SELECT key, value FROM meta"))["version"] == musicbrainz.VERSION
    names = {name for name, in database.execute("SELECT name FROM artist")}
    assert names == set(copy.artist_ids) == {tone.artist for tone in library.TONES} | {
        tone.album_artist for tone in library.TONES} | {"A Pianist"}
    albums = {tone.album for tone in library.TONES} | {library.CUE_ALBUM, "On the streamer", "On the share"}
    assert set(copy.release_ids) == albums
    assert database.execute("SELECT COUNT(*) FROM rg").fetchone() == (len(albums),)


def test_nothing_goes_by_the_id_of_something_else(copy: musicbrainz.MusicBrainzCopy):
    ids = [*copy.artist_ids.values(), *copy.release_ids.values(), *copy.recording_ids.values()]
    groups = [mbid(number + 1000) for number in range(1, len(copy.release_ids) + 1)]
    assert len({*ids, *groups}) == len(ids) + len(groups)


def test_every_track_has_a_recording_of_its_own(copy: musicbrainz.MusicBrainzCopy):
    titles = {(tone.album, tone.title) for tone in library.TONES} | {
        (library.CUE_ALBUM, title) for title in library.CUE_TITLES}
    assert set(copy.recording_ids) == titles | {("On the streamer", "Aria"), ("On the share", "Aria")}


def test_only_what_is_published_is_handed_out(copy: musicbrainz.MusicBrainzCopy, tmp_path: Path):
    (tmp_path / "secret").write_text("not for a box")
    with pytest.raises(FileNotFoundError):
        copy.file("../secret")
