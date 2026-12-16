"""Asking the server: the request, the answer's parsing and every way it fails."""

import json
import socket
import urllib.parse

import pytest

import smart_search_review as ssr
from fake_kalinka import EMPTY_LIST, FakeKalinka, Reply, card, track


def test_a_search_names_its_query_and_one_source_and_no_limit():
    url = ssr.search_url("http://box:8000", "calm piano & rain", "localfiles")
    path, _, query = url.partition("?")
    assert path == "http://box:8000/ai_search"
    assert urllib.parse.parse_qs(query) == {
        "query": ["calm piano & rain"], "sources": ["localfiles"],
    }


def test_a_query_in_any_script_reaches_the_server_intact():
    with FakeKalinka({"/ai_search": Reply(EMPTY_LIST)}) as fake:
        ssr.SearchClient(fake.url, timeout=5).search("грустная музыка «дождь»", "localfiles")
    assert fake.searches() == [{"query": ["грустная музыка «дождь»"], "sources": ["localfiles"]}]


@pytest.mark.parametrize("typed, base", [
    ("kalinka.local", "http://kalinka.local:8000"),
    ("192.168.1.20:8080", "http://192.168.1.20:8080"),
    ("http://kalinka.local:8000/", "http://kalinka.local:8000"),
    ("https://box.example", "https://box.example"),
    ("  kalinka.local  ", "http://kalinka.local:8000"),
])
def test_a_server_may_be_typed_the_way_testers_type_it(typed, base):
    assert ssr.server_base(typed) == base


def test_a_server_address_that_is_not_one_is_refused():
    with pytest.raises(ssr.ReviewError):
        ssr.server_base("kalinka.local:port")
    with pytest.raises(ssr.ReviewError):
        ssr.server_base("  ")


def test_tracks_come_out_in_the_order_the_server_ranked_them():
    payload = card(
        track("kalinka:localfiles:track:t3", "Third", "C", "Z"),
        track("kalinka:localfiles:track:t1", "First", "A", "X"),
        track("kalinka:localfiles:track:t2", "Second", "B", "Y"),
    )
    ranked = ssr.ranked_tracks(payload)
    assert [(t.rank, t.track_id) for t in ranked] == [
        (1, "kalinka:localfiles:track:t3"),
        (2, "kalinka:localfiles:track:t1"),
        (3, "kalinka:localfiles:track:t2"),
    ]
    assert (ranked[0].title, ranked[0].artist, ranked[0].album) == ("Third", "C", "Z")


def test_the_cards_name_is_not_relied_on():
    payload = card(track("kalinka:localfiles:track:t1", "A"), name="Something else entirely")
    assert [t.track_id for t in ssr.ranked_tracks(payload)] == ["kalinka:localfiles:track:t1"]


def test_ranks_run_on_across_cards_and_skip_what_is_not_a_track():
    album = {"id": "kalinka:localfiles:album:al", "name": "An album", "album": {}}
    payload = {"items": [
        card(track("kalinka:localfiles:track:a", "A"), album)["items"][0],
        card(track("kalinka:localfiles:track:b", "B"))["items"][0],
        track("kalinka:localfiles:track:c", "C"),
    ]}
    assert [(t.rank, t.title) for t in ssr.ranked_tracks(payload)] == [(1, "A"), (2, "B"), (3, "C")]


def test_a_track_without_a_full_entry_falls_back_on_its_browse_names():
    entry = {"id": "kalinka:localfiles:track:x", "name": "Name", "subname": "Artist"}
    [ranked] = ssr.ranked_tracks({"items": [{"sections": [entry]}]})
    assert (ranked.title, ranked.artist, ranked.album) == ("Name", "Artist", "")


def test_an_answer_that_is_not_a_browse_list_is_refused():
    no_id = {"items": [{"sections": [{"track": {"title": "x"}}]}]}
    for payload in ({"detail": "x"}, [], {"items": ["x"]}, no_id):
        with pytest.raises(ValueError):
            ssr.ranked_tracks(payload)


@pytest.mark.parametrize("given, local", [
    ("kalinka:localfiles:track:track_abc", "track_abc"),
    ("  kalinka:localfiles:track:track_abc ", "track_abc"),
    ("kalinka:localfiles:track:cue:a:1", "cue:a:1"),
    ("track_abc", "track_abc"),
])
def test_a_track_id_reduces_to_the_sources_own(given, local):
    assert ssr.local_track_id(given) == local


@pytest.mark.parametrize("given, entity", [
    ("track_abc", "kalinka:localfiles:track:track_abc"),
    (" kalinka:localfiles:track:track_abc", "kalinka:localfiles:track:track_abc"),
    ("kalinka:jamendo:track:123", "kalinka:jamendo:track:123"),
    ("", ""),
])
def test_a_track_id_grows_to_its_full_entity_id(given, entity):
    assert ssr.entity_track_id(given, "localfiles") == entity


def _answer(reply):
    with FakeKalinka({"/ai_search": reply}) as fake:
        return ssr.SearchClient(fake.url, timeout=0.5).search("q", "localfiles")


def test_an_answer_with_tracks_is_ok():
    answer = _answer(Reply(card(track("kalinka:localfiles:track:a", "A"))))
    assert (answer.outcome, len(answer.tracks), answer.error) == (ssr.OK, 1, "")
    assert answer.latency_ms > 0


def test_an_empty_answer_is_an_answer_and_not_a_failure():
    answer = _answer(Reply(EMPTY_LIST))
    assert (answer.outcome, answer.tracks) == (ssr.EMPTY, [])


def test_a_source_that_failed_is_an_http_error():
    answer = _answer(Reply({"detail": {"source": "localfiles"}}, status=503))
    assert answer.outcome == ssr.HTTP_ERROR
    assert answer.error.startswith("HTTP 503")


def test_a_slow_server_is_a_timeout():
    answer = _answer(Reply(EMPTY_LIST, delay_s=2.0))
    assert answer.outcome == ssr.TIMEOUT


def test_an_unreadable_answer_is_a_bad_response():
    assert _answer(Reply("<html>proxy error</html>")).outcome == ssr.BAD_RESPONSE


def test_a_server_that_is_not_there_is_unreachable():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    answer = ssr.SearchClient(f"http://127.0.0.1:{port}", timeout=2).search("q", "localfiles")
    assert answer.outcome == ssr.UNREACHABLE


def test_only_the_search_settings_numbers_and_switches_are_kept():
    values = {
        "base_config.search.ai_suggestions_limit": 20,
        "base_config.server.port": 8000,
        "input_modules.localfiles.ai_search.max_results": 20,
        "input_modules.localfiles.ai_search.mood.weight": 0.6,
        "input_modules.localfiles.ai_search.enabled": True,
        "input_modules.localfiles.ai_search.model_dir": "/var/lib/kalinka/models",
        "input_modules.localfiles.music_sources": [{"path": "/mnt/music"}],
        "input_modules.jamendo.ai_search_enabled": True,
    }
    assert ssr.search_settings(values, "localfiles") == {
        "ai_search.enabled": True,
        "ai_search.max_results": 20,
        "ai_search.mood.weight": 0.6,
        "search.ai_suggestions_limit": 20,
    }
    assert ssr.search_settings(values, "jamendo") == {
        "ai_search_enabled": True, "search.ai_suggestions_limit": 20,
    }


def test_server_info_reads_version_and_settings_and_notes_what_it_could_not():
    routes = {
        "/server/version": Reply({"server_version": "5.25.1", "api_version": "0.29"}),
        "/server/config": Reply({"values": {"base_config.search.ai_suggestions_limit": 20}}),
    }
    with FakeKalinka(routes) as fake:
        info = ssr.SearchClient(fake.url, timeout=5).server_info("localfiles")
    assert info == {"server_version": "5.25.1", "api_version": "0.29",
                    "settings": {"search.ai_suggestions_limit": 20}, "notes": []}

    with FakeKalinka({"/server/version": Reply({"server_version": "5.1"})}) as fake:
        info = ssr.SearchClient(fake.url, timeout=5).server_info("localfiles")
    assert info["server_version"] == "5.1"
    assert info["notes"] == ["settings unavailable: HTTP 404 Not Found"]


def test_the_client_only_reads():
    routes = {"/ai_search": Reply(EMPTY_LIST), "/server/version": Reply({}),
              "/server/config": Reply({"values": {}})}
    with FakeKalinka(routes) as fake:
        client = ssr.SearchClient(fake.url, timeout=5)
        client.search("q", "localfiles")
        client.server_info("localfiles")
    assert {(method, path) for method, path, _ in fake.requests} == {
        ("GET", "/ai_search"), ("GET", "/server/version"), ("GET", "/server/config"),
    }


def test_a_failed_search_records_no_address():
    answer = _answer(Reply({}, status=500))
    assert "127.0.0.1" not in json.dumps(vars(answer), default=str)
