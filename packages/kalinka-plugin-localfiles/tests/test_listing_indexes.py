"""The listings of a whole library: what they answer, and that indexes built
on an existing library answer them without its rows."""

import asyncio
import itertools
import random
import re
import sqlite3

import pytest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import _LISTING_INDEXES, init_db
from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb
from kalinka_plugin_localfiles.enricher.enricher_db import AsyncEnricherDb
from kalinka_plugin_localfiles.input_module_db import (
    ListingFilter,
    LocalFilesInputModuleDb,
    fold_for_match,
)

ALBUMS, ARTISTS, TRACKS = 30, 12, 240
GENRES = ("Rock", "Jazz; Blues", "Électro", None)


def _fill(conn: sqlite3.Connection, seed: int) -> None:
    pick = random.Random(seed)
    conn.executemany(
        "INSERT INTO artists (id, name) VALUES (?, ?)",
        [(f"ar{n}", pick.choice(("Björk", "Queen", "Air")) + f" {n}") for n in range(ARTISTS)],
    )
    conn.executemany(
        "INSERT INTO albums (id, title, artist_id, genre, year) VALUES (?, ?, ?, ?, ?)",
        [
            (
                f"al{n}",
                pick.choice(("Night-Songs", "Blue", "Été")) + f" {n}",
                f"ar{pick.randrange(ARTISTS)}",
                pick.choice(GENRES),
                pick.choice((1985, 1991, 2004, None)),
            )
            for n in range(ALBUMS)
        ],
    )
    for n in range(TRACKS):
        cue = n % 7 == 0
        file_id = f"disc{n // 21}" if cue else f"t{n}"
        path = f"/music/{file_id}.flac"
        conn.execute(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format,"
            " cue_file_id, cue_segment, track_number)"
            " VALUES (?, ?, ?, ?, ?, 'flac', ?, ?, ?)",
            (
                f"t{n}",
                pick.choice(("Come Together", "Don't Stop", "Ночь", "A_B")) + f" {n}",
                "unknown_album" if n % 11 == 0 else f"al{pick.randrange(ALBUMS)}",
                "unknown_artist" if n % 13 == 0 else f"ar{pick.randrange(ARTISTS)}",
                path,
                file_id if cue else None,
                "{}" if cue else None,
                n,
            ),
        )
        # Few distinct dates, so the order often rests on the tie-break.
        if n % 17:
            conn.execute(
                "INSERT OR IGNORE INTO library_file (file_id, current_path, first_indexed)"
                " VALUES (?, ?, ?)",
                (file_id, path, pick.randrange(1000, 1012)),
            )


@pytest.fixture
def config(tmp_path):
    config = LocalFilesConfig(
        db_path=str(tmp_path / "test.db"), artwork_path=str(tmp_path / "art")
    )
    asyncio.run(init_db(config.db_path))
    return config


def _expected_recent(conn, kinds, filter):
    """Recently Added worked out in Python from the plain tables."""
    conn.row_factory = sqlite3.Row
    albums = {row["id"]: row for row in conn.execute("SELECT * FROM albums")}
    artists = {row["id"]: row for row in conn.execute("SELECT * FROM artists")}
    dates = dict(conn.execute("SELECT file_id, first_indexed FROM library_file"))
    tracks = [
        (row, dates[row["cue_file_id"] or row["id"]])
        for row in conn.execute("SELECT * FROM tracks")
        if (row["cue_file_id"] or row["id"]) in dates
    ]

    def title(album):
        return "Singles & loose tracks" if album["id"] == "unknown_album" else album["title"]

    def named(*names):
        names = [fold_for_match(name) for name in names]
        return all(
            any(word in name for name in names)
            for word in fold_for_match(filter.text).split()
        )

    def tagged(on):
        genres = [
            {fold_for_match(g) for g in (album["genre"] or "").split(";")} for album in on
        ]
        has = lambda genre: any(genre in of for of in genres)  # noqa: E731
        return (
            (not filter.genre_any or any(map(has, filter.genre_any)))
            and all(map(has, filter.genre_all))
            and not any(map(has, filter.genre_none))
            and (
                not filter.decades
                or any((album["year"] or 0) // 10 * 10 in filter.decades for album in on)
            )
        )

    found = []
    if "track" in kinds:
        for row, added in tracks:
            album = albums[row["album_id"]]
            if named(row["title"], title(album), artists[row["artist_id"]]["name"]) and tagged([album]):
                found.append(("track", row["id"], added))
    if "album" in kinds:
        for id, album in albums.items():
            added = [added for row, added in tracks if row["album_id"] == id]
            if id != "unknown_album" and added and named(
                album["title"], artists[album["artist_id"]]["name"]
            ) and tagged([album]):
                found.append(("album", id, max(added)))
    if "artist" in kinds:
        for id, artist in artists.items():
            own = [(row, added) for row, added in tracks if row["artist_id"] == id]
            if id != "unknown_artist" and own and named(artist["name"]) and tagged(
                [albums[row["album_id"]] for row, _ in own]
            ):
                found.append(("artist", id, max(added for _, added in own)))
    found.sort(key=lambda item: (-item[2], item[0], item[1]))
    return [item[:2] for item in found]


FILTERS = [
    ListingFilter(),
    ListingFilter(text="bjork"),
    ListingFilter(text="songs together"),
    ListingFilter(text="ночь"),
    ListingFilter(text="a_b"),
    ListingFilter(text="don t stop"),
    ListingFilter(text="singles"),
    ListingFilter(genre_any=("rock", "electro")),
    ListingFilter(genre_all=("jazz", "blues")),
    ListingFilter(genre_none=("rock",)),
    ListingFilter(decades=(1980, 2000)),
    ListingFilter(text="blue", genre_none=("jazz",), decades=(1990,)),
]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_recently_added_matches_the_plain_tables(config, seed):
    with sqlite3.connect(config.db_path) as conn:
        _fill(conn, seed)
    db = LocalFilesInputModuleDb(config)
    kinds = [(), ("album",), ("track",), ("artist",), ("artist", "album")]
    with sqlite3.connect(config.db_path) as conn:
        for wanted, filter in itertools.product(kinds, FILTERS):
            expected = _expected_recent(
                conn, wanted or ("album", "track", "artist"), filter
            )
            for offset, limit in ((0, 1000), (0, 7), (7, 7), (len(expected) + 5, 7), (0, 0)):
                rows, total = db.list_recently_added(offset, limit, wanted, filter)
                assert total == len(expected), (wanted, filter)
                assert [(kind, row["id"]) for kind, row in rows] == expected[
                    offset : offset + limit
                ], (wanted, filter, offset)


def test_recent_totals_match_the_listings(config):
    db = LocalFilesInputModuleDb(config)
    assert db.recently_added_totals() == {"album": 0, "track": 0, "artist": 0}
    with sqlite3.connect(config.db_path) as conn:
        _fill(conn, 4)
    assert db.recently_added_totals() == {
        kind: db.list_recently_added(kinds=(kind,))[1]
        for kind in ("album", "track", "artist")
    }


@pytest.mark.parametrize(
    "change",
    [
        None,
        "DELETE FROM tracks",
        "DELETE FROM library_file",
        "UPDATE tracks SET album_id = 'unknown_album'",
        "UPDATE tracks SET artist_id = 'unknown_artist'",
        "UPDATE tracks SET album_id = 'gone', artist_id = 'gone'",
        "DELETE FROM favorites WHERE kind = 'album'",
        "UPDATE favorites SET item_id = 'gone'",
    ],
)
def test_a_kind_is_there_exactly_when_its_count_is_above_zero(config, change):
    db = LocalFilesInputModuleDb(config)
    with sqlite3.connect(config.db_path) as conn:
        _fill(conn, 8)
        conn.executemany(
            "INSERT INTO favorites (kind, item_id, marked_at_ms) VALUES (?, ?, 5)",
            [("track", "t1"), ("album", "al1"), ("artist", "ar1")],
        )
        if change:
            conn.execute(change)
    recent = db.recently_added_totals()
    for kind in ("album", "track", "artist"):
        assert db.has_recently_added(kind) == (recent[kind] > 0), kind
    for kind in ("album", "track", "artist", "playlist"):
        assert db.has_kind(kind) == (db.get_kind_total(kind) > 0), kind
        assert db.has_favorites(kind) == (db.list_favorites((kind,), limit=0)[1] > 0), kind


def _index_names(path):
    with sqlite3.connect(path) as conn:
        return {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }


def _contents(path):
    with sqlite3.connect(path) as conn:
        return {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in ("tracks", "albums", "artists", "library_file", "favorites")
        }


def _as_released_in_5_26_1(path):
    with sqlite3.connect(path) as conn:
        for name in (*_LISTING_INDEXES, "idx_tracks_cue"):
            conn.execute(f"DROP INDEX {name}")
        conn.execute("CREATE INDEX idx_tracks_file_path ON tracks (file_path)")
        conn.execute("CREATE INDEX idx_tracks_artist_id ON tracks (artist_id)")
        conn.execute("DROP INDEX idx_jobs_coverage")
        conn.execute("DROP INDEX idx_jobs_claim")
        conn.execute(
            "CREATE INDEX idx_jobs_pending ON embedding_jobs (status, stage)"
            " WHERE status IN ('pending', 'failed')"
        )
        conn.execute(
            "CREATE INDEX idx_jobs_stage_version ON embedding_jobs (stage, model_version)"
        )


def test_an_existing_library_gains_the_indexes_and_keeps_its_rows(config, caplog):
    with sqlite3.connect(config.db_path) as conn:
        _fill(conn, 5)
        conn.execute("INSERT INTO favorites (kind, item_id, marked_at_ms) VALUES ('track', 't1', 5)")
        # Files the scan has not recorded are backfilled at start.
        conn.execute("UPDATE tracks SET last_updated = 900")
    asyncio.run(init_db(config.db_path))
    before = _contents(config.db_path)
    _as_released_in_5_26_1(config.db_path)
    caplog.set_level("INFO")

    asyncio.run(init_db(config.db_path))

    names = _index_names(config.db_path)
    assert set(_LISTING_INDEXES) <= names
    assert "idx_tracks_file_path" not in names
    assert "idx_tracks_artist_id" not in names
    assert {"idx_jobs_coverage", "idx_jobs_claim"} <= names
    assert not {"idx_jobs_stage_version", "idx_jobs_pending"} & names
    assert _contents(config.db_path) == before
    assert "Library indexes built" in caplog.text

    caplog.clear()
    asyncio.run(init_db(config.db_path))
    assert _contents(config.db_path) == before
    assert "library index" not in caplog.text.lower()


def test_the_backfill_dates_only_files_that_have_no_record(config):
    with sqlite3.connect(config.db_path) as conn:
        _fill(conn, 6)
        conn.execute("UPDATE tracks SET last_updated = 900")
        recorded = dict(conn.execute("SELECT file_id, first_indexed FROM library_file"))
        whole = {row[0] for row in conn.execute("SELECT id FROM tracks WHERE cue_segment IS NULL")}
    asyncio.run(init_db(config.db_path))
    with sqlite3.connect(config.db_path) as conn:
        after = dict(conn.execute("SELECT file_id, first_indexed FROM library_file"))
    assert whole - set(recorded)
    assert after == {**dict.fromkeys(whole, 900), **recorded}


def _plan_steps(config, read):
    db = LocalFilesInputModuleDb(config)
    conn = db._get_connection()
    db._get_connection = lambda: conn
    statements = []
    conn.set_trace_callback(statements.append)
    read(db)
    conn.set_trace_callback(None)
    steps = [
        row[3]
        for statement in statements
        if statement.lstrip().upper().startswith(("SELECT", "WITH"))
        for row in conn.execute("EXPLAIN QUERY PLAN " + statement)
    ]
    assert steps
    return steps


def _row_scans(config, read):
    """The steps of ``read``'s queries that go through the rows of tracks."""
    return [
        step
        for step in _plan_steps(config, read)
        if step.startswith(("SCAN t ", "SCAN tracks", "SEARCH t "))
        and "COVERING" not in step
        and "sqlite_autoindex_tracks" not in step
        and "PRIMARY KEY" not in step
    ]


def test_artist_tracks_are_counted_in_the_index_and_paged_without_sorting(config):
    with sqlite3.connect(config.db_path) as conn:
        _fill(conn, 7)
    steps = _plan_steps(config, lambda db: db.get_artist_orphan_tracks("ar1", 10, 5))
    assert any("COVERING INDEX idx_tracks_artist_title" in step for step in steps)
    assert not any("TEMP B-TREE" in step for step in steps)


@pytest.mark.parametrize(
    "read",
    [
        lambda db: db.list_recently_added(),
        lambda db: db.list_recently_added(filter=ListingFilter(text="blue")),
        lambda db: db.list_recently_added(filter=ListingFilter(genre_any=("rock",))),
        lambda db: db.recently_added_totals(),
        lambda db: [db.has_recently_added(k) for k in ("album", "track", "artist")],
        lambda db: [db.has_kind(k) for k in ("album", "track", "artist")],
        lambda db: db.list_kind("artist", alphabetical=True),
        lambda db: db.get_artist_covers("ar1", 4),
        lambda db: db.list_kind("track", alphabetical=True),
        lambda db: db.list_kind(
            "track", filter=ListingFilter(genre_any=("rock",)), alphabetical=True
        ),
        lambda db: db.count_letters("track"),
        lambda db: db.count_letters("track", ListingFilter(genre_any=("rock",))),
        lambda db: db.get_library_listing(),
        lambda db: db.search_tracks("blue"),
        lambda db: db.list_subfolders("/music"),
        lambda db: db.list_subfolders("/music", filter=ListingFilter(text="blue")),
        lambda db: db.get_folder_covers("/music", 4),
    ],
)
def test_a_listing_of_the_library_reads_no_track_rows_but_the_page(config, read):
    with sqlite3.connect(config.db_path) as conn:
        _fill(conn, 7)
    assert _row_scans(config, read) == []


@pytest.mark.parametrize(
    "count",
    [
        lambda config: AsyncEnricherDb(config).get_enrichment_coverage(),
        lambda config: AsyncEmbedderDb(config).get_embedding_coverage(),
    ],
)
def test_polled_progress_reads_no_track_or_job_rows(config, count, monkeypatch):
    statements = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", traced)
        asyncio.run(count(config))
    with connect(config.db_path) as conn:
        steps = [
            row[3]
            for statement in statements
            if statement.lstrip().upper().startswith("SELECT")
            for row in conn.execute("EXPLAIN QUERY PLAN " + statement)
        ]
    read = [step for step in steps if re.match(r"(SCAN|SEARCH) (tracks|t|j2?)\b", step)]
    assert read
    assert [step for step in read if "COVERING INDEX" not in step] == []
