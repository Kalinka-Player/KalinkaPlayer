"""D: what the owner had is still there, and the databases are sound."""

from __future__ import annotations

import pytest

import owner
from compare import changed_rows, damage, missing_schema, rows
from library import TRACK_COUNT
from streamer import SOURCE, Streamer
from subject import FRESH, RESTORED, UPGRADED, Subject, read_state

LIBRARY = "localfiles.db"
#: What a listing shows of each kind, and what files a track.
CORE = {
    "tracks": ("title", "album_id", "artist_id", "duration", "track_number", "disc_number", "file_path", "format",
               "cue_segment", "replaygain_gain", "replaygain_album_gain"),
    "albums": ("title", "artist_id", "year", "genre", "track_count"),
    "artists": ("name",),
    "library_file": ("current_path", "size_bytes", "first_indexed"),
}

kept = pytest.mark.stages(UPGRADED, RESTORED)


def _table(state: dict, name: str, database: str = LIBRARY) -> dict:
    return state["databases"][database]["tables"][name]


@pytest.mark.item("D1", "Every database passes SQLite's integrity and foreign key checks")
def test_the_databases_are_sound(subject: Subject):
    state = subject.after or read_state(subject.machine)
    assert state["databases"]
    assert not damage(state)


@pytest.mark.item("D2", "No table or column that held data is gone")
@pytest.mark.stages(UPGRADED)
def test_no_table_or_column_is_lost(subject: Subject):
    assert not missing_schema(subject.before, subject.after)


@pytest.mark.item("D3", "An upgraded database has everything a new one has")
@pytest.mark.stages(FRESH)
def test_a_migrated_database_matches_a_new_one(subject: Subject):
    if subject.upgraded_state is None:
        pytest.skip("the upgrade stage has not run in this work folder")
    assert not missing_schema(read_state(subject.machine), subject.upgraded_state, indexes=True)


@pytest.mark.item("D4", "The same tracks, albums and artists, under the same ids")
@kept
@pytest.mark.parametrize("table", CORE)
def test_the_library_is_the_same(subject: Subject, table: str):
    before, after = (_table(state, table) for state in (subject.before, subject.after))
    assert not changed_rows(before, after, CORE[table])
    assert len(after["rows"]) == len(before["rows"])


@pytest.mark.item("D4", "The same tracks, albums and artists, under the same ids")
@kept
def test_the_listing_is_the_same(subject: Subject, streamer: Streamer):
    listed = {title: track["id"] for title, track in streamer.tracks().items()}
    assert listed == subject.belongings.track_ids


@pytest.mark.item("D5", "No track is orphaned: each has its album, its artist and its file")
def test_nothing_is_orphaned(subject: Subject):
    state = subject.after or read_state(subject.machine)
    albums, artists, files = ({key[0] for key in rows(_table(state, name))} for name in ("albums", "artists", "library_file"))
    tracks = rows(_table(state, "tracks"))
    assert len(tracks) == TRACK_COUNT
    orphans = [row["title"] for (track_id,), row in tracks.items()
               if row["album_id"] not in albums or row["artist_id"] not in artists
               or (row["cue_file_id"] or track_id) not in files]
    assert not orphans


@pytest.mark.item("D6", "The favourites are the same")
@kept
def test_the_favourites_are_the_same(subject: Subject, streamer: Streamer):
    assert not changed_rows(_table(subject.before, "favorites"), _table(subject.after, "favorites"))
    marked = streamer.get("/favorite/ids", sources=SOURCE)
    belongings = subject.belongings
    assert set(marked["tracks"]) == {belongings.track_ids[title] for title in owner.FAVOURITE_TRACKS}
    assert marked["albums"] == [belongings.favourite_album]
    assert marked["artists"] == [belongings.favourite_artist]


@pytest.mark.item("D7", "The collections hold the same tracks in the same order")
@kept
def test_the_collections_are_the_same(subject: Subject, streamer: Streamer):
    before, after = (state["databases"]["collections.db"]["tables"] for state in (subject.before, subject.after))
    for table in before:
        assert not changed_rows(before[table], after[table]), table
    for name, titles in owner.COLLECTIONS.items():
        entries = streamer.browse(subject.belongings.collections[name])
        assert tuple(entry["track"]["title"] for entry in entries) == titles


@pytest.mark.item("D8", "The queue, the place in it and its modes are the same")
@kept
def test_the_queue_is_the_same(subject: Subject):
    queue = subject.queue_on_arrival
    assert tuple(track["title"] for track in queue["tracks"]) == owner.QUEUED
    assert queue["index"] == owner.QUEUE_PLACE
    assert queue["mode"]["repeat_all"] is True and queue["mode"]["shuffle"] is False


@pytest.mark.item("D9", "Smart Search's analysis is kept, not made again")
@kept
def test_the_analysis_is_kept(subject: Subject):
    before, after = (_table(state, "tracks") for state in (subject.before, subject.after))
    # Before 5.28.0 it could not listen to DSD and MP4.
    place = before["columns"].index("embedding_clap_audio")
    analysed = {**before, "rows": [row for row in before["rows"] if row[place]]}
    assert len(analysed["rows"]) >= TRACK_COUNT - 2
    assert not changed_rows(analysed, after, ("embedding_clap_audio", "embedding_version", "embedded_at"))


@pytest.mark.item("D10", "Smart Search's index covers exactly the library, DSD included")
@pytest.mark.since("5.28.0")
def test_the_analysis_is_complete(subject: Subject):
    state = subject.after or read_state(subject.machine)
    database = state["databases"][LIBRARY]
    analysed = sum(1 for row in rows(_table(state, "tracks")).values() if row["embedding_clap_audio"])
    assert analysed == TRACK_COUNT
    assert database["virtual_tables"]["vec_tracks_clap"] == analysed
