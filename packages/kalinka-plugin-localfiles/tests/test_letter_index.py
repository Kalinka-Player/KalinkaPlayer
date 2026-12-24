"""Where each letter starts in Albums, Artists, Tracks and folders."""

import asyncio
import random
import sqlite3

import pytest
from kalinka_plugin_sdk.datamodel import EntityId, EntityType
from kalinka_plugin_sdk.filters import FilterQuery, UnsupportedFilter

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.folder_ids import encode_folder_id
from kalinka_plugin_localfiles.input_module_db import (
    LocalFilesInputModuleDb,
    fold_for_match,
)
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule

NAMES = (
    "Abba", "abacus", "Élan", "E\u0301tude", "echo", "Ångström", "(What's the Story)",
    "...", "", "99 Luftballons", "1999", "_private", "Ночь", "ночной", "Ёлка", "Ibiza",
    "\u0131l\u0131k", "İstanbul", "ßtraße", "Ærø", "Østen", "東京", "ﬁne", "Ωmega", "Ａｉｒ",
    " leading", "'Til", "ა", "¿Qué?", "٣",
)


@pytest.fixture
def module(tmp_path):
    config = LocalFilesConfig(
        db_path=str(tmp_path / "test.db"), artwork_path=str(tmp_path / "art")
    )
    asyncio.run(init_db(config.db_path))
    return LocalFilesInputModule(config, LocalFilesInputModuleDb(config))


def _fill(module, loose=True):
    pick = random.Random(1)
    with sqlite3.connect(module.db_manager.db_path) as conn:
        for n, name in enumerate(NAMES * 3):
            conn.execute("INSERT INTO artists (id, name) VALUES (?, ?)", (f"ar{n}", name))
            conn.execute(
                "INSERT INTO albums (id, title, artist_id, genre) VALUES (?, ?, ?, ?)",
                (f"al{n}", name, f"ar{n}", pick.choice(("Rock", "Jazz", None))),
            )
            conn.execute(
                "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format,"
                " duration) VALUES (?, ?, ?, ?, ?, 'flac', 60)",
                (
                    f"t{n}",
                    name,
                    "unknown_album" if loose and n % 9 == 0 else f"al{n}",
                    f"ar{n}",
                    f"/music/{n}.flac",
                ),
            )
            conn.execute(
                "INSERT INTO library_file (file_id, current_path, first_indexed)"
                " VALUES (?, ?, ?)",
                (f"t{n}", f"/music/{n}.flac", n),
            )


def _catalog(endpoint):
    return EntityId(id=endpoint, type=EntityType.CATALOG, source="localfiles")


def _index(module, endpoint, filter=None):
    return asyncio.run(module.letter_index(_catalog(endpoint), filter))


def _browse(module, endpoint, filter=None, offset=0, limit=1000):
    return asyncio.run(module.browse(_catalog(endpoint), offset, limit, filter))


@pytest.mark.parametrize("endpoint", ["albums", "artists", "tracks"])
@pytest.mark.parametrize(
    "document", [{}, {"q": {"contains": "e"}}, {"genre": {"any": ["rock"]}}]
)
def test_each_letter_starts_where_the_listing_first_shows_it(module, endpoint, document):
    _fill(module)
    filter = FilterQuery(document)
    listing = _browse(module, endpoint, filter)
    starts = {}
    for offset, item in enumerate(listing.items):
        pinned = item.id.id == "unknown_album"
        starts.setdefault("" if pinned else fold_for_match(item.name)[:1], offset)

    index = _index(module, endpoint, filter)

    assert len(starts) > 3
    assert index.total == listing.total
    assert [(fold_for_match(s.letter), s.offset) for s in index.letters] == list(starts.items())
    assert len({s.letter for s in index.letters}) == len(index.letters)


def test_letters_are_capitals_without_accents_in_listing_order(module):
    _fill(module)
    letters = [start.letter for start in _index(module, "artists").letters]
    assert letters == [
        "", "1", "9", "_", "A", "E", "F", "I", "L", "Q", "S", "T", "U", "W",
        "Æ", "Ø", "ı", "Ω", "Е", "Н", "٣", "ა", "東",
    ]


def test_the_loose_tracks_come_ahead_of_the_letters_only_while_there_are_any(module):
    with sqlite3.connect(module.db_manager.db_path) as conn:
        conn.execute("INSERT INTO albums (id, title, artist_id) VALUES ('a', 'Air', 'unknown_artist')")
    assert [(s.letter, s.offset) for s in _index(module, "albums").letters] == [("A", 0)]
    with sqlite3.connect(module.db_manager.db_path) as conn:
        conn.execute(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format)"
            " VALUES ('t', 'X', 'unknown_album', 'unknown_artist', '/x', 'flac')"
        )
    index = _index(module, "albums")
    assert [(s.letter, s.offset) for s in index.letters] == [("", 0), ("A", 1)]
    assert index.total == 2


def test_an_empty_listing_has_an_empty_index(module):
    index = _index(module, "tracks")
    assert (index.total, index.letters) == (0, [])


def test_the_catalogs_that_have_an_index_say_so(module):
    _fill(module)
    root = {item.id.id: item for item in _browse(module, "root").items}
    assert {id for id, item in root.items() if item.catalog.letter_index} == {
        "albums", "artists", "tracks", "files",
    }
    assert root["recent"].sections
    assert not any(shelf.catalog.letter_index for shelf in root["recent"].sections)


@pytest.mark.parametrize(
    "endpoint", ["root", "recent", "recent-tracks", "favourite-albums", "playlists"]
)
def test_a_catalog_in_another_order_has_no_index(module, endpoint):
    assert _index(module, endpoint) is None


def test_a_filter_the_listing_does_not_offer_is_refused(module):
    with pytest.raises(UnsupportedFilter):
        _index(module, "albums", FilterQuery({"origin": {"any": ["US"]}}))


class _Roots:
    def __init__(self, roots):
        self._roots = roots

    def canonical_roots(self, locations):
        return list(self._roots)


def _library(tmp_path, *roots):
    config = LocalFilesConfig(
        db_path=str(tmp_path / "folders.db"), artwork_path=str(tmp_path / "art")
    )
    asyncio.run(init_db(config.db_path))
    pick = random.Random(2)
    paths = [f"/music/{name}/{n}.flac" for n, name in enumerate(NAMES * 2) if name]
    paths += [f"/music/{n}.flac" for n in range(7)]
    paths += ["/music/Abba/Live/a.flac", "/other/x.flac"]
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("INSERT INTO artists (id, name) VALUES ('ar', 'Artist')")
        for n, path in enumerate(paths):
            conn.execute(
                "INSERT INTO albums (id, title, artist_id, genre) VALUES (?, ?, 'ar', ?)",
                (f"al{n}", "Album", pick.choice(("Rock", "Jazz"))),
            )
            conn.execute(
                "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format,"
                " duration) VALUES (?, 'Song', ?, 'ar', ?, 'flac', 60)",
                (f"t{n}", f"al{n}", path),
            )
    return LocalFilesInputModule(
        config, LocalFilesInputModuleDb(config), storage_source=lambda: _Roots(roots)
    )


def _folder(path):
    return "folder." + encode_folder_id(path)


@pytest.mark.parametrize("endpoint", ["files", _folder("/music")])
@pytest.mark.parametrize(
    "document", [{}, {"q": {"contains": "e"}}, {"genre": {"any": ["rock"]}}]
)
def test_a_folder_is_indexed_by_its_subfolders_then_its_tracks(tmp_path, endpoint, document):
    module = _library(tmp_path, "/music")
    filter = FilterQuery(document)
    listing = _browse(module, endpoint, filter)
    folders = [item.name for item in listing.items if item.catalog]
    starts = {}
    for offset, name in enumerate(folders):
        starts.setdefault(fold_for_match(name)[:1], offset)

    index = _index(module, endpoint, filter)

    assert len(starts) > 3
    assert index.total == listing.total
    assert [(fold_for_match(s.letter), s.offset) for s in index.letters] == list(starts.items())
    tracks = listing.total - len(folders)
    assert index.tracks_offset == (len(folders) if tracks else None)
    assert tracks > 0 or document == {"q": {"contains": "e"}}


def test_a_folder_of_one_kind_says_so(tmp_path):
    module = _library(tmp_path, "/music")
    tracks = _index(module, _folder("/music/Abba/Live"))
    assert (tracks.total, tracks.letters, tracks.tracks_offset) == (1, [], 0)
    assert _index(module, "tracks").tracks_offset is None


def test_several_music_sources_have_no_index_but_their_folders_do(tmp_path):
    module = _library(tmp_path, "/music", "/other")
    assert _index(module, "files") is None
    root = {item.id.id: item for item in _browse(module, "root").items}
    assert not root["files"].catalog.letter_index
    assert all(item.catalog.letter_index for item in _browse(module, "files").items)
    assert _index(module, _folder("/other")).total == 1


def test_a_folder_outside_the_library_has_no_index(tmp_path):
    module = _library(tmp_path, "/music")
    assert _index(module, _folder("/other")) is None
    assert _index(module, "folder.nonsense") is None


def test_a_filter_a_folder_does_not_offer_is_refused(tmp_path):
    with pytest.raises(UnsupportedFilter):
        _index(_library(tmp_path, "/music"), "files", FilterQuery({"decade": {"any": ["1990"]}}))
