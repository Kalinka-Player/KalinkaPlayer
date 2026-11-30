"""What a path says is filled in after a library's files are read.

Reading a file asks its tags only, so tracks reach the library as fast as
their tags can be read. What the tags left out is filled in from the paths
afterwards, a batch at a time: the title, artist and track and disc numbers
of the track, and a year for an album without one.
"""

import sqlite3
from contextlib import closing

import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.filename_model.assembler import PathMetadata
from kalinka_plugin_localfiles.indexer import indexer as indexer_module
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb

UNTAGGED = "Nick Cave/Murder Ballads/03 Stagger Lee.flac"


def _write(path, tags=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    if tags:
        audio = FLAC(str(path))
        for key, value in tags.items():
            audio[key] = value
        audio.save()
    return path


@pytest_asyncio.fixture
async def library(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    return FileIndexer(config, AsyncIndexerDb(config)), music, config


def _paths_say(monkeypatch, **fields):
    said = []

    def parse(path, root):
        said.append(path)
        return PathMetadata(**{"title": "Stagger Lee", **fields})

    monkeypatch.setattr(indexer_module, "parse_music_path", parse)
    return said


def _track(config, path):
    with closing(sqlite3.connect(config.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return dict(
            conn.execute(
                "SELECT t.*, a.name AS artist_name, al.year AS album_year "
                "FROM tracks t JOIN artists a ON a.id = t.artist_id "
                "JOIN albums al ON al.id = t.album_id WHERE t.file_path = ?",
                (str(path),),
            ).fetchone()
        )


@pytest.mark.asyncio
async def test_a_scan_reads_every_file_before_it_asks_any_path(library, monkeypatch):
    fi, music, config = library
    for n in (1, 2, 3):
        _write(music / "Nick Cave" / "Murder Ballads" / f"0{n} Song {n}.flac")
    events = []
    extract = fi._extract_metadata

    def read(storage, path):
        events.append("read")
        return extract(storage, path)

    def parse(path, root):
        events.append("parse")
        return PathMetadata(title="Song")

    monkeypatch.setattr(fi, "_extract_metadata", read)
    monkeypatch.setattr(indexer_module, "parse_music_path", parse)

    await fi.run_scan()

    assert events == ["read"] * 3 + ["parse"] * 3


@pytest.mark.asyncio
async def test_grouping_asks_no_path_the_fill_has_answered(library, monkeypatch):
    fi, music, config = library
    for n in (1, 2, 3):
        _write(music / "Nick Cave" / "Murder Ballads" / f"0{n} Song {n}.flac")
    said = _paths_say(monkeypatch, album="Murder Ballads")

    await fi.run_scan()

    assert len(said) == 3


@pytest.mark.asyncio
async def test_a_scan_fills_in_what_the_tags_left_out(library, monkeypatch):
    fi, music, config = library
    path = _write(music / UNTAGGED)
    _paths_say(monkeypatch, artist="Nick Cave", track_number=3, year=1996)

    await fi.run_scan()

    track = _track(config, path)
    assert (track["title"], track["artist_name"], track["track_number"]) == (
        "Stagger Lee", "Nick Cave", 3,
    )


@pytest.mark.asyncio
async def test_a_tagged_value_is_never_replaced(library, monkeypatch):
    fi, music, config = library
    path = _write(music / UNTAGGED, {"title": "Stagger Lee (live)"})
    _paths_say(monkeypatch, artist="Nick Cave")

    await fi.run_scan()

    track = _track(config, path)
    assert (track["title"], track["artist_name"]) == ("Stagger Lee (live)", "Nick Cave")


@pytest.mark.asyncio
async def test_a_watched_new_file_gets_what_its_path_says(library, monkeypatch):
    fi, music, config = library
    path = _write(music / UNTAGGED)
    _paths_say(monkeypatch, artist="Nick Cave")

    await fi.handle_incremental_changes({("file_closed", str(path))})

    assert _track(config, path)["artist_name"] == "Nick Cave"


@pytest.mark.asyncio
async def test_a_new_artist_is_named_as_from_a_folder(library, monkeypatch):
    """A guess, so it may not displace a name a tag gave the same artist."""
    fi, music, config = library
    path = _write(music / UNTAGGED)
    _paths_say(monkeypatch, artist="Nick Cave")

    await fi.run_scan()

    artist_id = _track(config, path)["artist_id"]
    with closing(sqlite3.connect(config.db_path)) as conn:
        (source,) = conn.execute(
            "SELECT source FROM resolved_origin WHERE entity_type = 'artist' "
            "AND entity_id = ? AND field = 'name'",
            (artist_id,),
        ).fetchone()
    assert source == "folder_name"


@pytest.mark.asyncio
async def test_an_album_without_a_year_takes_the_paths(library, monkeypatch):
    fi, music, config = library
    path = _write(music / UNTAGGED, {"album": "Murder Ballads"})
    _paths_say(monkeypatch, year=1996)

    await fi.process_file(str(path))

    assert _track(config, path)["album_year"] == 1996


@pytest.mark.asyncio
async def test_an_album_with_a_year_keeps_it(library, monkeypatch):
    fi, music, config = library
    folder = music / "Nick Cave" / "Murder Ballads"
    _write(folder / "01 Song.flac", {"album": "Murder Ballads", "date": "1996"})
    path = _write(folder / "02 Other.flac", {"album": "Murder Ballads"})
    _paths_say(monkeypatch, year=2011)

    await fi.process_file(str(folder / "01 Song.flac"))
    await fi.process_file(str(path))

    assert _track(config, path)["album_year"] == 1996


@pytest.mark.asyncio
async def test_a_file_read_without_its_fill_is_filled_by_the_next_pass(
    library, monkeypatch
):
    """As after a crash between the scan's two steps: the read left the
    track waiting, and it waits until a pass reaches it."""
    fi, music, config = library
    path = _write(music / UNTAGGED)
    _paths_say(monkeypatch, artist="Nick Cave")
    fi._batch_fills_paths = True
    await fi.process_file(str(path))
    fi._batch_fills_paths = False
    assert _track(config, path)["title"] == "03 Stagger Lee.flac"

    filled = await fi._fill_from_paths([str(music)])

    assert filled.tracks == {_track(config, path)["id"]}
    assert _track(config, path)["title"] == "Stagger Lee"


@pytest.mark.asyncio
async def test_a_file_under_an_unavailable_root_waits(library, monkeypatch):
    fi, music, config = library
    path = _write(music / UNTAGGED)
    said = _paths_say(monkeypatch, artist="Nick Cave")
    fi._batch_fills_paths = True
    await fi.process_file(str(path))
    fi._batch_fills_paths = False

    filled = await fi._fill_from_paths([])

    assert (filled.tracks, filled.unreached, said) == (set(), True, [])


def _album_artist(config, path):
    with closing(sqlite3.connect(config.db_path)) as conn:
        return conn.execute(
            "SELECT a.name FROM tracks t JOIN albums al ON al.id = t.album_id "
            "JOIN artists a ON a.id = al.artist_id WHERE t.file_path = ?",
            (str(path),),
        ).fetchone()[0]


@pytest.mark.asyncio
async def test_an_album_no_tag_named_the_artist_of_takes_the_paths(library, monkeypatch):
    fi, music, config = library
    path = _write(music / UNTAGGED, {"album": "Murder Ballads"})
    _paths_say(monkeypatch, artist="Nick Cave")
    fi._batch_fills_paths = True
    await fi.process_file(str(path))
    fi._batch_fills_paths = False
    assert _album_artist(config, path) == "Unknown Artist"

    await fi._fill_from_paths([str(music)])

    assert _album_artist(config, path) == "Nick Cave"


@pytest.mark.asyncio
async def test_an_album_a_tag_named_the_artist_of_keeps_it(library, monkeypatch):
    fi, music, config = library
    folder = music / "Nick Cave" / "Murder Ballads"
    _write(folder / "01 Song.flac", {"album": "Murder Ballads", "artist": "The Bad Seeds"})
    path = _write(folder / "02 Other.flac", {"album": "Murder Ballads"})
    _paths_say(monkeypatch, artist="Nick Cave")
    fi._batch_fills_paths = True
    await fi.process_file(str(folder / "01 Song.flac"))
    await fi.process_file(str(path))
    fi._batch_fills_paths = False

    await fi._fill_from_paths([str(music)])

    assert _track(config, path)["artist_name"] == "Nick Cave"
    assert _album_artist(config, path) == "The Bad Seeds"
