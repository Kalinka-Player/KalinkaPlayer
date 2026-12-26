"""F, the library: browsing, filtering, searching, marking and collecting."""

from __future__ import annotations

import shlex
import unicodedata

import pytest

import library
from streamer import SOURCE, Streamer
from subject import Subject
from waiting import wait_until

_WATCH_TIMEOUT_S = 180.0


def _catalog(name: str) -> str:
    return f"kalinka:{SOURCE}:catalog:{name}"


def _names(items: list[dict]) -> list[str]:
    return [item["name"] for item in items]


def _filed_under(name: str) -> str:
    """The name as the letter index reads it: without its article, its accents and leading signs."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    return plain.lstrip("( '").upper().removeprefix("THE ")


def _filter_value(streamer: Streamer, shelf: str, field: str, name: str) -> str:
    values = streamer.get(f"/browse/{_catalog(shelf)}/filter/{field}/values", limit=100)["items"]
    return next(value["id"] for value in values if value["name"].casefold() == name.casefold())


@pytest.fixture(scope="module")
def tracks(streamer: Streamer) -> dict[str, dict]:
    return streamer.tracks()


@pytest.mark.item("F1", "My Library opens on its shelves, and each lists what is in the library")
def test_the_shelves_list_the_library(streamer: Streamer, tracks: dict[str, dict]):
    shelves = streamer.browse(_catalog("root"))
    assert {"Artists", "Albums", "Tracks", "Folders", "Recently added"} <= {
        name for shelf in shelves for name in (shelf["name"], *_names(shelf.get("sections") or []))}
    assert len(tracks) == library.TRACK_COUNT
    made = {tone.title for tone in library.TONES} | set(library.CUE_TITLES)
    assert made <= set(tracks)
    assert {tone.album for tone in library.TONES} | {library.CUE_ALBUM} <= set(_names(streamer.browse(_catalog("albums"))))
    assert {tone.album_artist for tone in library.TONES} - {"Various Artists"} <= set(
        _names(streamer.browse(_catalog("artists"))))


@pytest.mark.item("F2", "An album lists its tracks in order, across discs and from a cue sheet")
@pytest.mark.parametrize("album", ("Signal Path", "Two Halves", "Überraschung — №1", "Four Corners", library.CUE_ALBUM))
def test_an_album_lists_its_tracks(streamer: Streamer, album: str):
    albums = {item["name"]: item["id"] for item in streamer.browse(_catalog("albums"))}
    expected = library.CUE_TITLES if album == library.CUE_ALBUM else tuple(
        tone.title for tone in library.TONES if tone.album == album)
    assert tuple(_names(streamer.browse(albums[album]))) == expected


@pytest.mark.item("F3", "Folders lead down to the files, on the streamer and on the network share")
def test_folders_lead_to_the_files(streamer: Streamer):
    def titles_below(folder: str, depth: int = 0) -> set[str]:
        found: set[str] = set()
        for item in streamer.browse(folder):
            if item.get("track"):
                found.add(item["track"]["title"])
            elif depth < 6:
                found |= titles_below(item["id"], depth + 1)
        return found

    assert titles_below(_catalog("files")) == set(streamer.tracks())


@pytest.mark.item("F4", "Filters narrow a listing by genre, decade and text, alone and together")
def test_filters_narrow_a_listing(streamer: Streamer):
    jazz = _filter_value(streamer, "tracks", "genre", "Jazz")
    electronic = _filter_value(streamer, "tracks", "genre", "Electronic")
    eighties = _filter_value(streamer, "tracks", "decade", "1980s")

    def narrowed(**selectors) -> set[str]:
        return set(_names(streamer.browse(_catalog("tracks"), selectors)))

    assert narrowed(genre={"any": [jazz]}) == {"Layer Three", "Floor Curve", "Long Block"}
    assert narrowed(decade={"any": [eighties]}) >= {"Layer Three", "Floor Curve", "Long Block"}
    both = narrowed(genre={"any": [jazz, electronic]})
    assert {"Layer Three", "Carrier"} <= both and "Density" not in both
    assert not narrowed(genre={"none": [jazz]}) & {"Layer Three", "Floor Curve", "Long Block"}
    assert narrowed(genre={"any": [electronic]}, q={"contains": "sideb"}) == {"Sideband"}


@pytest.mark.item("F5", "The letter index points at where each letter starts")
@pytest.mark.since("5.28.0")
def test_the_letter_index_matches_the_listing(streamer: Streamer):
    names = _names(streamer.browse(_catalog("albums")))
    index = streamer.get(f"/browse/{_catalog('albums')}/index")
    assert index["total"] == len(names)
    for letter in index["letters"]:
        if letter["letter"].isascii() and letter["letter"].isalpha():
            assert _filed_under(names[letter["offset"]]).startswith(letter["letter"])


@pytest.mark.item("F6", "Search finds artists, albums and tracks by name, in any script and despite accents")
@pytest.mark.parametrize("query, expected", (
    ("carrier", "Carrier"), ("signal path", "Signal Path"), ("lossy", "Lossy Letters"),
    ("夜の音", "夜の音"), ("ты и", "Ты и я"), ("bjork", "Björk Ångström"), ("contrapunctus 2", "Contrapunctus 2"),
))
def test_search_finds_by_name(streamer: Streamer, query: str, expected: str):
    assert expected in [name for name in _names(streamer.name_matches(query))]


@pytest.mark.item("F6", "Search finds artists, albums and tracks by name, in any script and despite accents")
def test_search_finds_nothing_for_nonsense(streamer: Streamer):
    assert streamer.name_matches("qzxwvkjq") == []


@pytest.mark.item("F7", "Smart Search answers a description with the music it describes")
def test_smart_search_finds_the_piano(streamer: Streamer):
    answer = streamer.get("/ai_search", query="solo classical piano", sources=SOURCE)
    found = [item["track"]["title"] for section in answer["items"] for item in section.get("sections") or []
             if item.get("track")]
    recorded = len(library.LOCAL_RECORDINGS.recordings) + len(library.SHARED_RECORDINGS.recordings)
    made = {tone.title for tone in library.TONES} | set(library.CUE_TITLES)
    assert found, answer
    piano = [title for title in found[:5] if title not in made]
    assert len(piano) >= 4, f"of {recorded} piano recordings, the first five answers were {found[:5]}"


@pytest.mark.item("F8", "Smart Search suggests something to search for")
def test_smart_search_has_suggestions(streamer: Streamer):
    suggested = streamer.get("/ai_search/suggestions", count=8)["suggestions"]
    assert len(suggested) == 8 and all(suggestion["query"] for suggestion in suggested)


@pytest.mark.item("F9", "A favourite can be marked, listed and unmarked")
def test_a_favourite_comes_and_goes(streamer: Streamer, tracks: dict[str, dict]):
    track = tracks["Envelope"]["id"]
    streamer.put(f"/favorite/add/{track}")
    try:
        listed = streamer.get("/favorite/list/track", sources=SOURCE, limit=50)["items"]
        assert listed[0]["id"] == track
        assert "Envelope" in _names(streamer.browse(_catalog("favourite-tracks")))
    finally:
        streamer.raw("DELETE", f"/favorite/remove/{track}")
    assert track not in streamer.get("/favorite/ids", sources=SOURCE)["tracks"]


@pytest.mark.item("F10", "A collection can be made, filled, reordered, renamed and deleted")
def test_a_collection_can_be_edited(streamer: Streamer, tracks: dict[str, dict]):
    made = streamer.post("/collections", json={"name": "Passing", "description": ""})["id"]
    try:
        items = [tracks[title]["id"] for title in ("North", "East", "South")]
        assert streamer.post(f"/collections/{made}/entries", json={"items": items})["added"] == 3
        entries = [entry["track"]["playlist_track_id"] for entry in streamer.browse(made)]
        edited = streamer.raw("PATCH", f"/collections/{made}/entries",
                              json={"remove": [entries[0]], "order": [entries[2], entries[1]]})
        assert edited.status_code == 200, edited.text
        assert _names(streamer.browse(made)) == ["South", "East"]
        assert streamer.raw("PATCH", f"/collections/{made}", json={"name": "Renamed"}).json()["name"] == "Renamed"
        assert "Renamed" in _names(streamer.name_matches("renamed", source="collections"))
    finally:
        assert streamer.raw("DELETE", f"/collections/{made}").status_code == 204
    assert "Renamed" not in _names(streamer.name_matches("renamed", source="collections"))


@pytest.mark.item("F11", "Covers are served, from the files and drawn for what has none")
def test_covers_are_served(streamer: Streamer, tracks: dict[str, dict]):
    for title in ("Carrier", "Aria"):
        image = tracks[title]["album"].get("image") or {}
        url = image.get("large") or image.get("small") or image.get("thumbnail")
        assert url, f"{title} has no cover"
        response = streamer.raw("GET", url)
        assert response.status_code == 200 and response.headers["content-type"].startswith("image/")
        assert len(response.content) > 1000


@pytest.mark.item("F12", "A file added to a folder appears by itself, and goes when it is deleted")
def test_the_library_follows_its_folder(subject: Subject, streamer: Streamer):
    source = library.tone("North")
    folder = f"{library.MUSIC_DIR}/Late Arrival"
    late = f"{folder}/99 Late.mp3"
    retitle = f"from mutagen.easyid3 import EasyID3; tags = EasyID3({late!r}); tags['title'] = 'Late'; tags.save()"

    def listed() -> bool:
        return "Late" in streamer.tracks()

    try:
        subject.machine.run(f"mkdir -p '{folder}' && cp '{source.location}' '{late}'"
                            f" && /opt/kalinka/venv/bin/python -c {shlex.quote(retitle)} && chown -R kalusr: '{folder}'")
        wait_until(listed, timeout=_WATCH_TIMEOUT_S, what="the new file to appear")
    finally:
        subject.machine.run(f"rm -rf '{folder}'")
    wait_until(lambda: not listed(), timeout=_WATCH_TIMEOUT_S, what="the deleted file to go")
