"""My Library keeps the listener's favourite tracks, albums, artists and
playlists, lists them most recently marked first, and shows them on its root
as a Favourites catalog of one shelf per kind."""

import asyncio
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from kalinka_plugin_sdk.datamodel import EntityId, EntityType
from kalinka_plugin_sdk.filters import FilterQuery
from kalinka_plugin_sdk.inputmodule import SearchType, SourceUnavailableError

from kalinka_plugin_localfiles import localfiles
from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule


def _seed(db_path: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO artists (id, name, last_updated) VALUES (?, ?, 0)",
            [("z", "Zulu"), ("a", "Alpha")],
        )
        conn.executemany(
            "INSERT INTO albums (id, title, artist_id, genre, last_updated)"
            " VALUES (?, ?, ?, ?, 0)",
            [
                ("zebra", "Zebra", "z", "Jazz"),
                ("echoes", "Echoes", "z", "Rock"),
                ("single", "Alone", "a", "Jazz"),
            ],
        )
        conn.executemany(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format,"
            " duration, last_updated) VALUES (?, ?, ?, ?, ?, 'flac', 60, 0)",
            [
                ("t_z", "Zebra song", "zebra", "z", "/music/z.flac"),
                ("t_e", "Echo", "echoes", "z", "/music/e.flac"),
                ("t_s", "Alone", "single", "a", "/music/s.flac"),
                ("t_loose", "Loose", "unknown_album", "a", "/music/l.flac"),
            ],
        )
        conn.execute(
            "INSERT INTO library_file (file_id, current_path, first_indexed)"
            " SELECT id, file_path, 0 FROM tracks"
        )
        conn.execute(
            "INSERT INTO playlists (id, name, created_by, created_at, last_updated)"
            " VALUES ('mix', 'Evening', 'test', 0, 0)"
        )


@pytest.fixture
def config(tmp_path):
    config = LocalFilesConfig(
        db_path=str(tmp_path / "library.db"),
        artwork_path=str(tmp_path / "covers"),
    )
    asyncio.run(init_db(config.db_path))
    _seed(config.db_path)
    return config


def tick_every(monkeypatch, ms):
    """Make each mark come ``ms`` after the one before, from Unix second 1000."""
    ticks = iter(range(1000 * 10**9, 2000 * 10**9, ms * 10**6))
    monkeypatch.setattr(localfiles, "time", SimpleNamespace(time_ns=lambda: next(ticks)))


@pytest.fixture
def module(config, monkeypatch):
    tick_every(monkeypatch, 10_000)
    return LocalFilesInputModule(config, LocalFilesInputModuleDb(config))


def _id(kind: str, id: str) -> str:
    return EntityId(id=id, type=EntityType(kind), source="localfiles").to_string


def mark(module, kind, id):
    asyncio.run(module.add_to_favorite(_id(kind, id)))


def unmark(module, kind, id):
    asyncio.run(module.remove_from_favorite(_id(kind, id)))


def held(module):
    answer = asyncio.run(module.get_favorite_ids())
    return {
        kind: [entity.id for entity in getattr(answer, kind)]
        for kind in ("tracks", "albums", "artists", "playlists")
    }


def listed(module, type, filter="", offset=0, limit=50):
    return asyncio.run(module.list_favorite(type, filter, offset, limit))


def browse(module, endpoint, filter=None, offset=0, limit=50):
    return asyncio.run(
        module.browse(
            EntityId(id=endpoint, type=EntityType.CATALOG, source="localfiles"),
            offset=offset,
            limit=limit,
            filter=FilterQuery.model_validate(filter or {}),
        )
    )


def ids(listing):
    return [item.id.id for item in listing.items]


def run_sql(config, sql, *params):
    with sqlite3.connect(config.db_path) as conn:
        conn.execute(sql, params)


def test_nothing_is_a_favourite_at_first(module):
    assert held(module) == {"tracks": [], "albums": [], "artists": [], "playlists": []}
    assert listed(module, SearchType.track).total == 0


def test_each_kind_is_kept_and_read_back(module):
    mark(module, "track", "t_z")
    mark(module, "album", "echoes")
    mark(module, "artist", "a")
    mark(module, "playlist", "mix")

    assert held(module) == {
        "tracks": ["t_z"],
        "albums": ["echoes"],
        "artists": ["a"],
        "playlists": ["mix"],
    }
    answer = asyncio.run(module.get_favorite_ids())
    assert answer.tracks[0] == EntityId(
        id="t_z", type=EntityType.TRACK, source="localfiles"
    )
    assert ids(listed(module, SearchType.album)) == ["echoes"]
    assert listed(module, SearchType.album).items[0].album.title == "Echoes"
    assert ids(listed(module, SearchType.playlist)) == ["mix"]


def test_most_recently_marked_come_first_dated_when_marked(module):
    for track in ("t_s", "t_z", "t_e"):
        mark(module, "track", track)

    favourites = listed(module, SearchType.track)
    assert ids(favourites) == ["t_e", "t_z", "t_s"]
    assert [item.timestamp for item in favourites.items] == [1020, 1010, 1000]
    assert held(module)["tracks"] == ["t_e", "t_z", "t_s"]


def test_marks_within_one_second_keep_their_order(module, monkeypatch):
    tick_every(monkeypatch, 300)
    for track in ("t_s", "t_z", "t_e"):
        mark(module, "track", track)

    favourites = listed(module, SearchType.track)
    assert ids(favourites) == ["t_e", "t_z", "t_s"]
    assert [item.timestamp for item in favourites.items] == [1000, 1000, 1000]


def test_marking_a_favourite_again_keeps_when_it_was_marked(module):
    mark(module, "track", "t_z")
    mark(module, "track", "t_e")
    mark(module, "track", "t_z")

    favourites = listed(module, SearchType.track)
    assert ids(favourites) == ["t_e", "t_z"]
    assert favourites.items[1].timestamp == 1000


def test_unmarking_takes_only_that_one_and_unmarking_twice_succeeds(module):
    mark(module, "track", "t_z")
    mark(module, "track", "t_e")
    unmark(module, "track", "t_z")
    unmark(module, "track", "t_z")
    unmark(module, "album", "zebra")

    assert held(module)["tracks"] == ["t_e"]


def test_kinds_are_kept_apart(module):
    mark(module, "track", "t_z")
    assert listed(module, SearchType.album).total == 0
    unmark(module, "album", "t_z")
    assert held(module)["tracks"] == ["t_z"]


def test_an_item_the_library_lacks_cannot_be_marked(module):
    with pytest.raises(LookupError):
        mark(module, "track", "t_missing")
    with pytest.raises(LookupError):
        mark(module, "artist", "zebra")
    assert held(module)["tracks"] == []


@pytest.mark.parametrize("kind", ["album", "playlist"])
def test_the_loose_tracks_group_cannot_be_marked(module, kind):
    with pytest.raises(ValueError, match="Singles"):
        mark(module, kind, "unknown_album")


def test_a_filter_narrows_by_name_and_counts_what_it_leaves(module):
    for track in ("t_z", "t_e", "t_s"):
        mark(module, "track", track)

    favourites = listed(module, SearchType.track, filter="ZEBRA")
    assert ids(favourites) == ["t_z"]
    assert favourites.total == 1


def test_pages_count_the_whole_list(module):
    for track in ("t_z", "t_e", "t_s"):
        mark(module, "track", track)

    page = listed(module, SearchType.track, offset=1, limit=1)
    assert ids(page) == ["t_e"]
    assert page.total == 3


def test_a_regrouped_album_stays_a_favourite_under_its_new_id(module, config):
    mark(module, "album", "zebra")
    mark(module, "album", "echoes")
    with sqlite3.connect(config.db_path) as conn:
        conn.execute(
            "INSERT INTO albums (id, title, artist_id) VALUES ('merged', 'Both', 'z')"
        )
        conn.execute(
            "UPDATE tracks SET album_id = 'merged'"
            " WHERE album_id IN ('zebra', 'echoes')"
        )
        conn.execute("DELETE FROM albums WHERE id IN ('zebra', 'echoes')")
        conn.executemany(
            "INSERT INTO entity_id_alias (old_id, current_id, entity_type)"
            " VALUES (?, 'merged', 'album')",
            [("zebra",), ("echoes",)],
        )

    assert held(module)["albums"] == ["merged"]
    favourites = listed(module, SearchType.album)
    assert ids(favourites) == ["merged"]
    assert favourites.total == 1
    assert favourites.items[0].timestamp == 1010

    mark(module, "album", "merged")
    assert listed(module, SearchType.album).items[0].timestamp == 1010

    unmark(module, "album", "merged")
    assert held(module)["albums"] == []


def test_an_old_album_id_marks_and_unmarks_the_album_it_became(module, config):
    run_sql(
        config,
        "INSERT INTO entity_id_alias (old_id, current_id, entity_type)"
        " VALUES ('old_zebra', 'zebra', 'album')",
    )
    mark(module, "album", "old_zebra")
    assert held(module)["albums"] == ["zebra"]
    unmark(module, "album", "old_zebra")
    assert held(module)["albums"] == []


def test_an_alias_is_not_followed_from_an_id_in_use_again(module, config):
    run_sql(
        config,
        "INSERT INTO entity_id_alias (old_id, current_id, entity_type)"
        " VALUES ('zebra', 'echoes', 'album')",
    )
    mark(module, "album", "zebra")
    mark(module, "album", "echoes")
    assert sorted(held(module)["albums"]) == ["echoes", "zebra"]

    unmark(module, "album", "echoes")
    assert held(module)["albums"] == ["zebra"]


def test_a_deleted_playlists_favourite_goes_with_it(module, config):
    mark(module, "playlist", "mix")
    asyncio.run(module.playlist_delete(_id("playlist", "mix")))
    run_sql(
        config,
        "INSERT INTO playlists (id, name, created_by, created_at, last_updated)"
        " VALUES ('mix', 'Evening', 'test', 0, 0)",
    )

    assert held(module)["playlists"] == []


def test_a_playlist_deleted_while_it_is_marked_leaves_no_mark(
    module, config, monkeypatch
):
    db = module.db_manager
    lend = db._get_connection
    deleting = threading.Thread(target=db.delete_playlist, args=("mix",))

    class DeletedBeforeTheWrite:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, *params):
            if sql.startswith("INSERT INTO favorites"):
                deleting.start()
                deleting.join(timeout=0.2)
            return self._conn.execute(sql, *params)

    monkeypatch.setattr(db, "_get_connection", lambda: DeletedBeforeTheWrite(lend()))
    mark(module, "playlist", "mix")
    deleting.join()
    run_sql(
        config,
        "INSERT INTO playlists (id, name, created_by, created_at, last_updated)"
        " VALUES ('mix', 'Evening', 'test', 0, 0)",
    )

    assert held(module)["playlists"] == []


def test_a_favourite_whose_item_left_returns_with_it(module, config):
    mark(module, "track", "t_z")
    with sqlite3.connect(config.db_path) as conn:
        row = conn.execute("SELECT * FROM tracks WHERE id = 't_z'").fetchone()
        conn.execute("DELETE FROM tracks WHERE id = 't_z'")

    assert held(module)["tracks"] == []
    assert listed(module, SearchType.track).total == 0

    with sqlite3.connect(config.db_path) as conn:
        conn.execute(
            f"INSERT INTO tracks VALUES ({', '.join('?' for _ in row)})", row
        )
    assert held(module)["tracks"] == ["t_z"]


def test_an_unready_library_is_unavailable_not_empty(tmp_path):
    config = LocalFilesConfig(
        db_path=str(tmp_path / "missing.db"),
        artwork_path=str(tmp_path / "covers"),
    )
    module = LocalFilesInputModule(config, LocalFilesInputModuleDb(config))
    with pytest.raises(SourceUnavailableError):
        asyncio.run(module.get_favorite_ids())
    with pytest.raises(SourceUnavailableError):
        listed(module, SearchType.track)
    with pytest.raises(SourceUnavailableError):
        mark(module, "track", "t_z")


def test_root_shows_favourites_only_once_something_is_marked(module):
    assert "favourites" not in ids(browse(module, "root"))

    mark(module, "album", "zebra")
    root = browse(module, "root")
    assert ids(root)[-2:] == ["favourites", "playlists"]

    card = root.items[-2]
    assert card.name == "Favourites"
    assert [section.id.id for section in card.sections] == ["favourite-albums"]

    unmark(module, "album", "zebra")
    assert "favourites" not in ids(browse(module, "root"))


def test_favourites_open_on_one_shelf_per_marked_kind(module):
    mark(module, "playlist", "mix")
    mark(module, "track", "t_z")
    mark(module, "artist", "z")

    card = next(item for item in browse(module, "root").items if item.id.id == "favourites")
    assert [section.id.id for section in card.sections] == [
        "favourite-tracks",
        "favourite-artists",
        "favourite-playlists",
    ]
    assert ids(browse(module, "favourite-artists")) == ["z"]


def test_favourites_list_every_kind_by_when_marked_and_narrow_by_type(module):
    mark(module, "track", "t_z")
    mark(module, "album", "echoes")
    mark(module, "playlist", "mix")

    everything = browse(module, "favourites")
    assert ids(everything) == ["mix", "echoes", "t_z"]
    assert everything.total == 3

    tracks = browse(module, "favourites", {"type": {"any": ["track"]}})
    assert ids(tracks) == ["t_z"]


def test_favourite_shelves_take_the_kind_filters(module):
    mark(module, "album", "zebra")
    mark(module, "album", "echoes")

    jazz = browse(module, "favourite-albums", {"genre": {"any": ["jazz"]}})
    assert ids(jazz) == ["zebra"]


def test_the_type_filter_counts_favourites(module):
    mark(module, "track", "t_z")
    mark(module, "track", "t_e")
    mark(module, "artist", "a")

    values = asyncio.run(
        module.list_filter_values(
            EntityId(id="favourites", type=EntityType.CATALOG, source="localfiles"),
            "type",
        )
    )
    assert [(value.id, value.count) for value in values.items] == [
        ("track", 2),
        ("artist", 1),
    ]
