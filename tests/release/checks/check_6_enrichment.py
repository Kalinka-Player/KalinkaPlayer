"""E: My Library looks up what files do not say, in the copy of MusicBrainz it
downloads. It is switched on here only: before 5.28.0 there was nothing but
musicbrainz.org to ask, which is as slow and as often down as it likes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator

import pytest

import library
import musicbrainz
from compare import changed_rows, damage, rows
from streamer import Streamer
from subject import Subject, read_state

pytestmark = pytest.mark.since("5.28.0")

_ENRICHER = "input_modules.localfiles.enricher"
#: On, with only the sources the test answers for.
_SWITCHES = {
    f"{_ENRICHER}.enabled": True,
    f"{_ENRICHER}.plugins.wikidata.enabled": False,
    f"{_ENRICHER}.plugins.coverartarchive.enabled": False,
}
#: Nobody is credited by this name in particular.
_COMPILER = "Various Artists"


@dataclass(frozen=True)
class LookedUp:
    before: dict[str, Any]
    after: dict[str, Any]
    #: Whether the box had the copy already, from the checks on it before.
    had_copy: bool
    #: The parts of the copy it downloaded for these checks.
    downloaded: set[str]
    #: What the settings page says about the copy.
    status: str
    #: How far reading the tracks' details for Smart Search is.
    details: dict[str, Any]


def _apply(subject: Subject, streamer: Streamer, settings: dict[str, Any]) -> None:
    streamer.change_settings(settings)
    subject.machine.run("systemctl restart kalinka.service", timeout=900)
    subject.machine.wait_for_server()
    streamer.await_own_renderer()


@pytest.fixture(scope="module")
def looked_up(subject: Subject, streamer: Streamer) -> Iterator[LookedUp]:
    """The box before and after everything was looked up. Switched back after the last check."""
    values = streamer.settings()
    before = read_state(subject.machine)
    had_copy = subject.machine.succeeds(f"test -e {musicbrainz.ON_BOX}")
    asked_before = len(subject.host.requests())
    try:
        _apply(subject, streamer, _SWITCHES)
        streamer.await_enrichment()
        yield LookedUp(before, read_state(subject.machine), had_copy,
                       parts_in(subject.host.requests()[asked_before:]), streamer.musicbrainz_status(),
                       streamer.indexer_status()["clap_text"])
    finally:
        _apply(subject, streamer, {path: values[path] for path in _SWITCHES})


def parts_in(requests: list[dict[str, Any]]) -> set[str]:
    """The parts of the copy these requests were handed."""
    return {name for request in requests
            if request["method"] == "GET" and request["status"] == 200 and musicbrainz.SNAPSHOT_REPO in request["path"]
            and not (name := request["path"].rsplit("/", 1)[1]).endswith(".json")}


def _library(state: dict[str, Any], table: str) -> dict[str, Any]:
    return state["databases"]["localfiles.db"]["tables"][table]


@pytest.mark.item("E1", "Kalinka downloads its copy of MusicBrainz by itself, once, and says it uses it")
def test_the_copy_is_downloaded_and_used(subject: Subject, looked_up: LookedUp):
    assert looked_up.status.startswith("**Ready**") and musicbrainz.VERSION in looked_up.status, looked_up.status
    assert looked_up.downloaded == (set() if looked_up.had_copy else subject.host.musicbrainz.parts)


@pytest.mark.item("E2", "Every artist, album and track is matched from the copy while musicbrainz.org is down")
def test_everything_in_the_copy_is_matched(subject: Subject, looked_up: LookedUp):
    copy = subject.host.musicbrainz
    artists = {row["name"]: row["mbid"] for row in rows(_library(looked_up.after, "artists")).values()}
    albums = {row["title"]: row["mbid"] for row in rows(_library(looked_up.after, "albums")).values()}
    album_titles = {row["id"]: row["title"] for row in rows(_library(looked_up.after, "albums")).values()}
    tracks = {(album_titles.get(row["album_id"]), row["title"]): row["mbid"]
              for row in rows(_library(looked_up.after, "tracks")).values()}
    assert {name: artists.get(name) for name in copy.artist_ids if name != _COMPILER} == {
        name: mbid for name, mbid in copy.artist_ids.items() if name != _COMPILER}
    assert {title: albums.get(title) for title in copy.release_ids} == copy.release_ids
    assert tracks == copy.recording_ids


@pytest.mark.item("E3", "An album whose files name no genre gets one, and can be found by it")
def test_a_missing_genre_is_filled_in(streamer: Streamer, looked_up: LookedUp):
    genres = streamer.get("/browse/kalinka:localfiles:catalog:tracks/filter/genre/values", limit=100)["items"]
    found = [genre["id"] for genre in genres if genre["name"].casefold() == musicbrainz.GENRE]
    assert found, [genre["name"] for genre in genres]
    listed = streamer.browse("kalinka:localfiles:catalog:tracks", {"genre": {"any": found}})
    recorded = len(library.LOCAL_RECORDINGS.recordings) + len(library.SHARED_RECORDINGS.recordings)
    assert len(listed) == recorded


@pytest.mark.item("E4", "What files do say stays, and so do ids, favourites and collections")
def test_nothing_the_owner_had_changes(looked_up: LookedUp):
    before, after = looked_up.before, looked_up.after
    for table, columns in (("tracks", ("title", "album_id", "artist_id", "track_number", "disc_number", "file_path")),
                           ("albums", ("title", "artist_id", "year", "genre")), ("artists", ("name",)),
                           ("favorites", None)):
        assert not changed_rows(_library(before, table), _library(after, table), columns, blanks_may_fill=True), table
        assert len(_library(after, table)["rows"]) == len(_library(before, table)["rows"]), table
    collected = "collections.db"
    for table, contents in before["databases"].get(collected, {"tables": {}})["tables"].items():
        assert not changed_rows(contents, after["databases"][collected]["tables"][table]), table
    assert not damage(after)


@pytest.mark.item("E5", "Smart Search reads the tracks' details once they are filled in")
def test_smart_search_reads_the_details(looked_up: LookedUp):
    assert looked_up.details["done"] == looked_up.details["total"] == library.TRACK_COUNT, looked_up.details
