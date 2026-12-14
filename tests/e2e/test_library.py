"""A folder of music becomes a library: indexed, browsable and searchable."""

from __future__ import annotations

from music import ALBUM, ARTIST, SAMPLE_RATE, SOURCE, TITLES, TRACK_SECONDS


def _by_name(listing: dict, name: str) -> dict:
    names = [item["name"] for item in listing["items"]]
    assert name in names, f"{name!r} not among {names}"
    return listing["items"][names.index(name)]


def _matches(kalinka, query: str) -> list[dict]:
    return kalinka.get("/search/matches", query=query, sources=SOURCE)["items"]


def test_each_file_is_indexed_with_its_tags_and_length(kalinka, album):
    modules = kalinka.get("/server/modules")["input_modules"]
    library = next(module for module in modules if module["name"] == SOURCE)
    assert library["state"] == "ready", library["error_message"]

    for number, track in enumerate(album, start=1):
        indexed = kalinka.get(f"/get/{track.entity_id}")["track"]
        assert indexed["title"] == track.title
        assert indexed["track_number"] == number
        assert indexed["duration"] == TRACK_SECONDS
        assert indexed["performer"]["name"] == ARTIST
        assert indexed["album"]["title"] == ALBUM


def test_browsing_from_the_top_reaches_the_album_and_its_tracks(kalinka, album):
    my_library = _by_name(kalinka.get("/browse", limit=50), "My Library")
    shelves = kalinka.get(f"/browse/{my_library['id']}", limit=50)
    albums = kalinka.get(f"/browse/{_by_name(shelves, 'Albums')['id']}", limit=50)
    listed = _by_name(albums, ALBUM)
    assert listed["subname"] == ARTIST

    tracks = kalinka.get(f"/browse/{listed['id']}", limit=50)["items"]
    assert [item["track"]["title"] for item in tracks] == list(TITLES)
    assert [item["track"]["id"] for item in tracks] == [t.entity_id for t in album]
    assert [item["track"]["track_number"] for item in tracks] == [1, 2, 3]


def test_a_track_says_its_stored_format_wherever_it_is_listed(kalinka, album):
    stored = {
        "mime_type": "audio/flac",
        "audio_codec": "flac",
        "sample_rate": SAMPLE_RATE,
        "bits_per_sample": 16,
    }
    track = album[0]
    kalinka.post("/queue/add", json=[track.entity_id])

    got = kalinka.get(f"/get/{track.entity_id}")["track"]
    album_tracks = kalinka.get(f"/browse/{got['album']['id']}", limit=50)["items"]
    served = {
        "got": got,
        "browsed": album_tracks[0]["track"],
        "found": next(
            item["track"]
            for item in _matches(kalinka, track.title)
            if item["track"] and item["track"]["id"] == track.entity_id
        ),
        "queued": kalinka.get("/queue/list", limit=50)["items"][0],
    }

    for where, listed in served.items():
        assert {field: listed[field] for field in stored} == stored, where


def test_name_search_finds_each_track(kalinka, album):
    for track in album:
        hits = [item["track"] for item in _matches(kalinka, track.title)]
        assert track.entity_id in [hit["id"] for hit in hits if hit], track.title


def test_name_search_finds_the_album_and_the_artist(kalinka, album):
    assert any(
        item["album"] and item["album"]["title"] == ALBUM
        for item in _matches(kalinka, ALBUM)
    )
    assert any(
        item["artist"] and item["artist"]["name"] == ARTIST
        for item in _matches(kalinka, ARTIST)
    )


def test_the_content_route_serves_each_file_as_it_is_on_disk(kalinka, album):
    for track in album:
        served = kalinka.raw("GET", track.content_path)
        assert served.status_code == 200
        assert served.headers["content-type"].startswith("audio/flac")
        assert served.content == track.path.read_bytes()
