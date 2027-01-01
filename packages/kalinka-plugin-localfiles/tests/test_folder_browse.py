"""Browsing the library by folder: the tree is the indexed tracks' paths,
under the configured music sources, and nothing else."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from kalinka_plugin_sdk.datamodel import EntityId, EntityType, PreviewType
from kalinka_plugin_sdk.filters import FilterQuery, UnsupportedFilter

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles import input_module_db
from kalinka_plugin_localfiles.folder_ids import decode_folder_id, encode_folder_id
from kalinka_plugin_localfiles.input_module_db import (
    FolderSummary,
    LocalFilesInputModuleDb,
)
from fastapi import HTTPException
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule, track_id
from kalinka_plugin_sdk import mounts as sdk_mounts
from kalinka_plugin_sdk.mounts import Mount

TRACKS = [
    ("t_loose", "/lib/music/loose.flac", "unknown_album"),
    ("t_b", "/lib/music/b/one.flac", "al_b"),
    ("t_cafe", "/lib/music/Café/x.flac", "al_b"),
    ("t_a11", "/lib/music/a/CD1/01.flac", "al_a"),
    ("t_a12", "/lib/music/a/CD1/02.flac", "al_a"),
    ("t_a21", "/lib/music/a/CD2/01.flac", "al_a"),
    ("t_notes", "/lib/music/a/Notes.flac", "al_notes"),
    ("t_alpha", "/lib/music/a/alpha.flac", "al_notes"),
    ("t_odd", "/lib/music/100%_done/z.flac", "al_b"),
    ("t_sibling", "/lib/music2/other.flac", "al_b"),
    ("t_out", "/elsewhere/out.flac", "al_b"),
    ("t_smb", "smb://nas/music/x/y.flac", "al_b"),
]


def _seed(db_path: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO artists (id, name) VALUES ('ar', 'Artist')")
        conn.executemany(
            "INSERT INTO albums (id, title, artist_id) VALUES (?, ?, 'ar')",
            [("al_a", "A"), ("al_b", "B"), ("al_notes", "Notes")],
        )
        conn.executemany(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format,"
            " duration) VALUES (?, ?, ?, 'ar', ?, 'flac', 600)",
            [(id, id, album, path) for id, path, album in TRACKS],
        )


class _Roots:
    def __init__(self, roots):
        self._roots = roots

    def canonical_roots(self, locations):
        return list(self._roots)


@pytest.fixture
def config(tmp_path):
    cfg = LocalFilesConfig(
        db_path=str(tmp_path / "test.db"),
        artwork_path=str(tmp_path / "artwork"),
    )
    asyncio.run(init_db(cfg.db_path))
    _seed(cfg.db_path)
    return cfg


@pytest.fixture
def db(config):
    return LocalFilesInputModuleDb(config)


def _module(config, db, roots):
    return LocalFilesInputModule(config, db, storage_source=lambda: _Roots(roots))


@pytest.fixture
def module(config, db):
    return _module(config, db, ["/lib/music", "/lib/music2", "/empty"])


def _browse(module, id, offset=0, limit=50, filter=None):
    return asyncio.run(module.browse(id, offset=offset, limit=limit, filter=filter))


def _catalog(endpoint):
    return EntityId(id=endpoint, type=EntityType.CATALOG, source="localfiles")


def _folder(path):
    return _catalog("folder." + encode_folder_id(path))


def _path_of(item):
    return decode_folder_id(item.id.id.removeprefix("folder."))


def test_a_folder_lists_its_subfolders_by_name_then_its_tracks(module):
    listing = _browse(module, _folder("/lib/music"))

    assert [item.name for item in listing.items] == [
        "100%_done",
        "a",
        "b",
        "Café",
        "t_loose",
    ]
    assert listing.total == 5
    assert [_path_of(item) for item in listing.items[:4]] == [
        "/lib/music/100%_done",
        "/lib/music/a",
        "/lib/music/b",
        "/lib/music/Café",
    ]
    assert listing.items[4].id == EntityId.from_string(
        "kalinka:localfiles:track:t_loose"
    )


def test_a_sibling_whose_name_extends_the_folders_is_not_inside_it(module):
    names = {item.name for item in _browse(module, _folder("/lib/music")).items}

    assert "other" not in names and "t_sibling" not in names


def test_pages_cross_from_folders_to_tracks_under_one_total(module):
    pages = [_browse(module, _folder("/lib/music"), offset, 2) for offset in (0, 2, 4)]

    assert [[item.name for item in page.items] for page in pages] == [
        ["100%_done", "a"],
        ["b", "Café"],
        ["t_loose"],
    ]
    assert {page.total for page in pages} == {5}


def test_tracks_directly_in_a_folder_sort_by_file_name_regardless_of_case(module):
    listing = _browse(module, _folder("/lib/music/a"))

    assert [item.name for item in listing.items] == ["CD1", "CD2", "t_alpha", "t_notes"]


def test_a_folder_says_what_is_directly_in_it_and_how_much_is_below(module):
    a = _browse(module, _folder("/lib/music")).items[1]

    assert a.name == "a"
    assert a.subname == "5 tracks"
    assert a.catalog.description == "2 folders · 2 tracks · 20 min"
    assert a.catalog.preview_config.type is PreviewType.FOLDER
    assert [spec.id for spec in a.catalog.filters] == ["q", "genre"]
    assert a.can_browse and a.can_add


def test_a_folder_holding_only_folders_can_still_be_added(config, db):
    module = _module(config, db, ["/"])

    lib = next(
        item for item in _browse(module, _folder("/")).items if item.name == "lib"
    )

    assert lib.can_add
    assert lib.catalog.description == "2 folders"


def test_a_library_of_several_sources_opens_on_each_that_holds_tracks(module):
    listing = _browse(module, _catalog("files"))

    assert [item.name for item in listing.items] == ["music", "music2"]
    assert [_path_of(item) for item in listing.items] == ["/lib/music", "/lib/music2"]
    assert listing.total == 2


def test_each_source_says_what_it_is_and_where(config, db, monkeypatch):
    mounts = [
        Mount("/", "ext4", "/dev/sda1"),
        Mount("/lib/music2", "cifs", "//nas/music"),
        Mount("/elsewhere", "fuse.sshfs", "me@host:/srv"),
    ]
    monkeypatch.setattr(sdk_mounts, "list_mounts", lambda: mounts)
    roots = ["/lib/music", "/lib/music2", "/elsewhere", "smb://nas/music"]
    module = _module(config, db, roots)

    listing = _browse(module, _catalog("files"))

    assert [item.subname for item in listing.items] == [
        "On this server · /lib/music",
        "Mounted SMB share · /lib/music2",
        "Mounted network share · /elsewhere",
        "SMB share on nas · /music",
    ]


def test_a_library_of_one_source_opens_on_its_own_folders(config, db):
    module = _module(config, db, ["/lib/music"])

    listing = _browse(module, _catalog("files"))

    assert [item.name for item in listing.items] == [
        "100%_done",
        "a",
        "b",
        "Café",
        "t_loose",
    ]


def test_the_library_is_never_added_whole(module):
    card = _browse(module, _catalog("root")).items[0]

    assert card.id.id == "files"
    assert not card.can_add
    assert _adds(module, _catalog("files")) == []


def test_a_share_is_browsed_like_a_folder(config, db):
    module = _module(config, db, ["smb://nas/music"])

    [x] = _browse(module, _catalog("files")).items

    assert _path_of(x) == "smb://nas/music/x"
    assert [item.name for item in _browse(module, x.id).items] == ["t_smb"]


def test_the_filesystem_root_as_a_source_does_not_double_its_separator(config, db):
    module = _module(config, db, ["/"])

    children = _browse(module, _catalog("files")).items

    assert [_path_of(item) for item in children] == ["/elsewhere", "/lib"]


def test_a_folder_outside_every_source_lists_nothing(module):
    assert _browse(module, _folder("/elsewhere")).items == []
    assert _browse(module, _folder("/lib")).items == []


def test_an_id_naming_no_folder_lists_nothing(module):
    listing = _browse(module, _catalog("folder.not+base64"))

    assert listing.items == [] and listing.total == 0


def test_a_folder_refuses_a_filter_it_never_offered(module):
    with pytest.raises(UnsupportedFilter):
        _browse(
            module,
            _folder("/lib/music"),
            filter=FilterQuery.model_validate({"type": {"any": ["track"]}}),
        )


def _names(module, id, selectors, offset=0, limit=50):
    listing = _browse(
        module, id, offset, limit, filter=FilterQuery.model_validate(selectors)
    )
    return [item.name for item in listing.items], listing.total


def _set_genres(config, genres):
    with sqlite3.connect(config.db_path) as conn:
        conn.executemany(
            "UPDATE albums SET genre = ? WHERE id = ?",
            [(genre, album) for album, genre in genres.items()],
        )


def test_a_search_keeps_matching_tracks_and_the_folders_holding_them(module):
    query = {"q": {"contains": "notes"}}

    assert _names(module, _folder("/lib/music"), query) == (["a"], 1)
    # t_alpha is on the album Notes; t_notes is named so.
    assert _names(module, _folder("/lib/music/a"), query) == (
        ["t_alpha", "t_notes"],
        2,
    )


def test_a_search_finds_a_folder_by_name_with_everything_in_it(module):
    query = {"q": {"contains": "cd1"}}

    assert _names(module, _folder("/lib/music"), query) == (["a"], 1)
    assert _names(module, _folder("/lib/music/a"), query) == (["CD1"], 1)
    assert _names(module, _folder("/lib/music/a/CD1"), query) == (
        ["t_a11", "t_a12"],
        2,
    )


def test_a_search_reads_paths_only_below_their_music_source(module):
    query = {"q": {"contains": "music"}}

    assert _names(module, _catalog("files"), query) == ([], 0)
    assert _names(module, _folder("/lib/music/a"), query) == ([], 0)


def test_a_filtered_folder_still_says_what_it_holds_in_all(module):
    a = _browse(
        module,
        _folder("/lib/music"),
        filter=FilterQuery.model_validate({"q": {"contains": "cd1"}}),
    ).items[0]

    assert a.subname == "5 tracks"
    assert a.catalog.description == "2 folders · 2 tracks · 20 min"


def test_a_genre_keeps_the_folders_and_tracks_of_its_albums(config, module):
    _set_genres(config, {"al_a": "Jazz", "al_notes": "Rock; Jazz", "al_b": "Rock"})

    jazz = {"genre": {"any": ["jazz"]}}
    assert _names(module, _folder("/lib/music"), jazz) == (["a"], 1)
    assert _names(module, _folder("/lib/music/a"), jazz)[0] == [
        "CD1",
        "CD2",
        "t_alpha",
        "t_notes",
    ]

    both = {"genre": {"all": ["jazz", "rock"]}}
    assert _names(module, _folder("/lib/music/a"), both)[0] == ["t_alpha", "t_notes"]

    not_jazz = {"genre": {"none": ["jazz"]}}
    assert _names(module, _folder("/lib/music"), not_jazz)[0] == [
        "100%_done",
        "b",
        "Café",
        "t_loose",
    ]


def test_a_search_and_a_genre_must_both_hold(config, module):
    _set_genres(config, {"al_a": "Jazz", "al_notes": "Rock"})

    assert _names(
        module,
        _folder("/lib/music/a"),
        {"q": {"contains": "notes"}, "genre": {"any": ["jazz"]}},
    ) == ([], 0)


def test_filtered_pages_cross_from_folders_to_tracks_under_one_total(module):
    query = {"q": {"contains": "artist"}}
    pages = [
        _names(module, _folder("/lib/music/a"), query, offset, 3) for offset in (0, 3)
    ]

    assert pages == [(["CD1", "CD2", "t_alpha"], 4), (["t_notes"], 4)]


def test_a_filtered_library_lists_only_the_sources_holding_a_match(module):
    assert _names(module, _catalog("files"), {"q": {"contains": "other"}}) == (
        ["music2"],
        1,
    )
    assert _names(module, _catalog("files"), {"q": {"contains": "artist"}}) == (
        ["music", "music2"],
        2,
    )


def test_a_filtered_library_of_one_source_still_opens_on_its_folders(config, db):
    module = _module(config, db, ["/lib/music"])

    assert _names(module, _catalog("files"), {"q": {"contains": "cd1"}}) == (
        ["a"],
        1,
    )


def _genres(module, id):
    values = asyncio.run(module.list_filter_values(id, "genre"))
    return [value.name for value in values.items]


def test_the_library_offers_every_genre_and_a_folder_the_genres_in_it(config, module):
    _set_genres(config, {"al_a": "Jazz", "al_notes": "Jazz", "al_b": "Rock"})

    assert _genres(module, _catalog("files")) == ["Jazz", "Rock"]
    assert _genres(module, _folder("/lib/music/a")) == ["Jazz"]
    assert _genres(module, _folder("/lib/music/b")) == ["Rock"]
    assert _genres(module, _folder("/elsewhere")) == []


def test_the_library_card_browses_in_the_folder_layout(module):
    cards = {item.id.id: item for item in _browse(module, _catalog("root")).items}
    library, recent = cards["files"], cards["recent"]

    assert library.id == _catalog("files")
    assert library.catalog.preview_config.type is PreviewType.FOLDER
    assert [spec.id for spec in library.catalog.filters] == ["q", "genre"]
    assert library.sections is None
    assert recent.id == _catalog("recent")
    assert recent.catalog.preview_config.type is not PreviewType.FOLDER


def test_summary_counts_direct_children_and_every_track_below(db):
    assert db.get_folder_summary("/lib/music/a") == FolderSummary(
        direct_folders=2, direct_tracks=2, direct_duration=1200, total_tracks=5
    )
    assert db.get_folder_summary("/nowhere") == FolderSummary(0, 0, 0, 0)


def _set_streams(config, streams):
    with sqlite3.connect(config.db_path) as conn:
        for id, (mime_type, stream) in streams.items():
            conn.execute("UPDATE tracks SET format = ? WHERE id = ?", (mime_type, id))
            conn.execute(
                "INSERT INTO track_evidence (track_id, stream_info) VALUES (?, ?)",
                (id, json.dumps(stream)),
            )


def _contents(item):
    held = item.catalog.contents
    return held.folders, [
        (format.audio_codec, format.sample_rate, format.bits_per_sample)
        for format in held.formats
    ]


CD = ("audio/flac", {"codec": "flac", "sample_rate": 44100, "bits_per_sample": 16})
HI_RES = ("audio/flac", {"codec": "flac", "sample_rate": 96000, "bits_per_sample": 24})
MP3 = ("audio/mpeg", {"codec": "mp3", "sample_rate": 44100})


def test_a_folder_says_what_is_directly_in_it(config, module):
    _set_streams(
        config,
        {
            "t_a11": HI_RES,
            "t_a12": HI_RES,
            "t_a21": CD,
            "t_notes": MP3,
            "t_alpha": MP3,
            "t_b": CD,
        },
    )
    top = {item.name: item for item in _browse(module, _folder("/lib/music")).items}
    inside = {item.name: item for item in _browse(module, _folder("/lib/music/a")).items}

    mp3 = ("mp3", 44100, None)
    assert _contents(top["a"]) == (2, [mp3])
    assert _contents(top["b"]) == (0, [("flac", 44100, 16)])
    assert _contents(inside["CD1"]) == (0, [("flac", 96000, 24)])
    assert _contents(asyncio.run(module.get(_folder("/lib/music/a")))) == (2, [mp3])


def test_each_music_source_says_what_is_directly_in_it(config, module):
    _set_streams(config, {"t_loose": CD, "t_sibling": MP3})

    roots = {item.name: item for item in _browse(module, _catalog("files")).items}

    assert _contents(roots["music"]) == (4, [("flac", 44100, 16)])
    assert _contents(roots["music2"]) == (0, [("mp3", 44100, None)])


def test_formats_come_most_common_first_and_once_each(config, module):
    aac = {"codec": "aac", "sample_rate": 44100}
    with sqlite3.connect(config.db_path) as conn:
        conn.executemany(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format)"
            " VALUES (?, 'x', 'al_b', 'ar', ?, '')",
            [(f"m{n}", f"/lib/music/mixed/{n}.m4a") for n in range(8)],
        )
    _set_streams(
        config,
        {
            "m0": CD,
            "m1": ("audio/mp4", {**aac, "bits_per_sample": 16}),
            "m2": ("audio/mp4", {**aac, "bits_per_sample": 16}),
            "m3": ("audio/mp4", {**aac, "bits_per_sample": 24}),
            "m4": ("audio/mp4", {**aac, "bits_per_sample": 24}),
            "m5": HI_RES,
            "m6": HI_RES,
            "m7": HI_RES,
        },
    )
    top = {item.name: item for item in _browse(module, _folder("/lib/music")).items}

    # AAC leads with four files, though neither depth reported for it does.
    assert _contents(top["mixed"]) == (
        0,
        [("aac", 44100, None), ("flac", 96000, 24), ("flac", 44100, 16)],
    )


def test_a_folder_of_folders_has_no_files_read(config, db, module, monkeypatch):
    asked = []
    read = db.get_folder_formats
    monkeypatch.setattr(
        db, "get_folder_formats", lambda paths: asked.extend(paths) or read(paths)
    )

    _browse(module, _catalog("files"))
    _browse(module, _folder("/lib"))
    _browse(module, _folder("/lib/music/a"))

    assert asked == [
        "/lib/music",
        "/lib/music2",
        "/lib/music/a/CD1",
        "/lib/music/a/CD2",
    ]


def test_a_large_folder_is_judged_by_tracks_from_all_through_it(config, db, module):
    flacs, mp3s = ([f"{kind}{n:03}" for n in range(count)] for kind, count in (("a", 100), ("b", 400)))
    with sqlite3.connect(config.db_path) as conn:
        conn.executemany(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format)"
            " VALUES (?, 'x', 'al_b', 'ar', ?, '')",
            [(id, f"/lib/music/flat/{id}") for id in flacs + mp3s],
        )
    _set_streams(config, {**dict.fromkeys(flacs, CD), **dict.fromkeys(mp3s, MP3)})

    rows = db.get_folder_formats({"/lib/music/flat": 500})["/lib/music/flat"]
    top = {item.name: item for item in _browse(module, _folder("/lib/music")).items}

    assert {row["audio_codec"]: row["tracks"] for row in rows} == {"flac": 4, "mp3": 16}
    assert _contents(top["flat"]) == (0, [("mp3", 44100, None), ("flac", 44100, 16)])


@pytest.mark.parametrize("held", [1, 3, 4, 5, 8, 9, 30])
def test_no_folder_has_more_tracks_read_than_the_most(config, db, monkeypatch, held):
    monkeypatch.setattr(input_module_db, "FORMAT_TRACKS_READ", 4)
    with sqlite3.connect(config.db_path) as conn:
        conn.executemany(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format)"
            " VALUES (?, 'x', 'al_b', 'ar', ?, 'audio/flac')",
            [(f"n{n}", f"/lib/music/many/{n}.flac") for n in range(held)],
        )

    [row] = db.get_folder_formats({"/lib/music/many": held})["/lib/music/many"]

    assert row["tracks"] <= 4
    assert row["tracks"] == held or held > 4 and row["tracks"] >= 2


def test_folders_there_was_no_time_to_read_leave_their_contents_out(
    config, module, monkeypatch
):
    monkeypatch.setattr(input_module_db, "FORMAT_READ_S", 0)
    with sqlite3.connect(config.db_path) as conn:
        conn.execute(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format)"
            " VALUES ('deep', 'x', 'al_b', 'ar', '/lib/music/z/CD1/1.flac', '')"
        )
    _set_streams(config, {"t_odd": CD, "t_alpha": MP3, "t_notes": MP3, "t_b": CD})

    page = _browse(module, _folder("/lib/music")).items
    folders = {item.name: item for item in page if item.catalog}

    # The first is read however long it takes; one of only folders needs no reading.
    assert list(folders)[0] == "100%_done"
    assert _contents(folders["100%_done"]) == (0, [("flac", 44100, 16)])
    assert folders["a"].catalog.contents is None
    assert folders["b"].catalog.contents is None
    assert _contents(folders["z"]) == (1, [])
    # What was there before is there still.
    assert folders["a"].catalog.description and folders["a"].subname


def test_folder_formats_are_found_in_the_path_index(config, db):
    conn = db._get_connection()
    statements = []
    conn.set_trace_callback(statements.append)
    db._get_connection = lambda: conn
    plan = []
    db.get_folder_formats({"/lib/music/a/CD1": 2})
    with sqlite3.connect(config.db_path) as plans:
        for statement in statements:
            plan += [row[3] for row in plans.execute("EXPLAIN QUERY PLAN " + statement)]

    # Only the tracks picked have their rows read.
    assert any("SEARCH t USING COVERING INDEX idx_tracks_folder" in step for step in plan)
    assert any("SEARCH t USING INTEGER PRIMARY KEY" in step for step in plan)
    assert not any(step.startswith("SCAN t") for step in plan)


def test_a_percent_or_underscore_in_a_name_is_literal(db):
    rows, total = db.list_folder_tracks("/lib/music/100%_done")

    assert [row["id"] for row in rows] == ["t_odd"] and total == 1
    assert db.list_folder_tracks("/lib/music/100")[1] == 0


def test_the_folder_queries_are_served_by_the_path_index(config):
    with sqlite3.connect(config.db_path) as conn:
        names = [row[1] for row in conn.execute("PRAGMA index_list(tracks)")]
    assert "idx_tracks_folder" in names


def _adds(module, entity_id, limit=50):
    ids = asyncio.run(module.tracks_to_add(entity_id, limit))
    return None if ids is None else [id.id for id in ids]


def test_a_folder_adds_everything_below_it_in_the_order_it_is_listed(module):
    assert _adds(module, _folder("/lib/music")) == [
        "t_odd",
        "t_a11",
        "t_a12",
        "t_a21",
        "t_alpha",
        "t_notes",
        "t_b",
        "t_cafe",
        "t_loose",
    ]


def test_each_source_adds_on_its_own(module):
    [music, music2] = _browse(module, _catalog("files")).items

    assert music.can_add and music2.can_add
    assert len(_adds(module, music.id)) == 9
    assert _adds(module, music2.id) == ["t_sibling"]


def test_a_large_folder_walked_a_subfolder_at_a_time_keeps_that_order(
    module, monkeypatch
):
    in_one_go = _adds(module, _folder("/lib/music"))
    monkeypatch.setattr(input_module_db, "_ORDERED_IN_ONE", 1)

    assert _adds(module, _folder("/lib/music")) == in_one_go
    assert _adds(module, _folder("/lib/music"), limit=4) == in_one_go[:4]


def test_what_a_folder_adds_stops_at_the_limit(module):
    assert _adds(module, _folder("/lib/music/a"), limit=2) == ["t_a11", "t_a12"]


def test_a_folder_outside_every_source_adds_nothing(module):
    assert _adds(module, _folder("/elsewhere")) == []
    assert _adds(module, _catalog("folder.%%")) == []


def test_other_catalogs_add_what_they_list(module):
    assert _adds(module, _catalog("recent")) is None
    assert (
        _adds(module, EntityId(id="al_a", type=EntityType.ALBUM, source="localfiles"))
        is None
    )


def test_a_listed_track_says_its_file_and_the_folder_that_lists_it(module):
    [one, _] = _browse(module, _folder("/lib/music/a/CD1")).items

    assert one.track.file_path == "/lib/music/a/CD1/01.flac"
    assert one.track.folder_id == _folder("/lib/music/a/CD1")
    assert [item.name for item in _browse(module, one.track.folder_id).items] == [
        "t_a11",
        "t_a12",
    ]


def test_a_track_in_a_sources_top_folder_names_the_source(module):
    track = asyncio.run(module.get(track_id("t_loose"))).track

    assert track.file_path == "/lib/music/loose.flac"
    assert track.folder_id == _folder("/lib/music")


def test_a_track_on_a_share_says_its_url(config, db):
    module = _module(config, db, ["smb://nas/music"])

    track = asyncio.run(module.get(track_id("t_smb"))).track

    assert track.file_path == "smb://nas/music/x/y.flac"
    assert track.folder_id == _folder("smb://nas/music/x")


def test_a_track_outside_every_source_names_no_folder(module):
    track = asyncio.run(module.get(track_id("t_out"))).track

    assert track.file_path == "/elsewhere/out.flac"
    assert track.folder_id is None


def test_a_folder_is_got_as_its_parent_lists_it(module):
    listed = next(
        item for item in _browse(module, _folder("/lib/music")).items if item.name == "a"
    )

    assert asyncio.run(module.get(listed.id)) == listed
    assert listed.catalog.preview_config.type == PreviewType.FOLDER


def test_a_folder_outside_every_source_is_not_got(module):
    for folder in (_folder("/elsewhere"), _catalog("folder.%%")):
        with pytest.raises(HTTPException) as refused:
            asyncio.run(module.get(folder))
        assert refused.value.status_code == 404
