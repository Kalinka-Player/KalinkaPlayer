"""The live-endpoint evaluation, against a stand-in server."""

import json

import analyze
import evaluate_endpoint
import heuristic_truth as truth
from fake_kalinka import EMPTY_LIST, FakeKalinka, Reply, card, track


def tid(local):
    return f"kalinka:localfiles:track:{local}"


LIBRARY = {
    "t_rock1": {"track_id": "t_rock1", "album_genre": "rock", "artist": "A", "title": "R1"},
    "t_rock2": {"track_id": "t_rock2", "album_genre": "rock", "artist": "A", "title": "R2"},
    "t_jazz": {"track_id": "t_jazz", "album_genre": "jazz", "artist": "B", "title": "J"},
}
QUERIES = {"categories": [
    {"name": "genre", "queries": [
        {"q": "rock music", "rule": {"album_genre_contains": ["rock"]}},
        {"q": "jazz", "rule": {"album_genre_contains": ["jazz"]}},
        {"q": "metal", "rule": {"album_genre_contains": ["metal"]}},
    ]},
    {"name": "mood", "queries": [{"q": "melancholic", "rule": None}]},
]}


def _search(params):
    query = params["query"][0]
    if query == "rock music":
        return Reply(card(track(tid("t_jazz"), "J"), track(tid("t_rock2"), "R2"),
                          track(tid("t_rock1"), "R1")))
    if query == "jazz":
        return Reply({"detail": {"source": "localfiles"}}, status=503)
    if query == "metal":
        return Reply(EMPTY_LIST)
    return Reply(card(track(tid("t_jazz"), "J")))


ROUTES = {
    "/ai_search": _search,
    "/server/version": Reply({"server_version": "5.25.1", "api_version": "0.29"}),
    "/server/config": Reply({"values": {"input_modules.localfiles.ai_search.max_results": 20,
                                        "input_modules.localfiles.ai_search.model_dir": "/x"}}),
}


def _evaluate(k=2):
    with FakeKalinka(ROUTES) as fake:
        out = evaluate_endpoint.evaluate(
            truth.review.SearchClient(fake.url, timeout=5), QUERIES, LIBRARY,
            "localfiles", k, truth.COMPLETE_FROM, log=lambda line: None)
    return out, fake


def _entry(out, query):
    return next(e for c in out["categories"].values() for e in c["per_query"] if e["query"] == query)


def test_every_query_asks_one_source_and_no_limit():
    _, fake = _evaluate()
    assert fake.searches()[1:] == [
        {"query": [q], "sources": ["localfiles"]}
        for q in ("rock music", "jazz", "metal", "melancholic")
    ]


def test_the_first_k_tracks_are_scored_in_the_servers_order_by_their_local_ids():
    out, _ = _evaluate(k=2)
    rock = _entry(out, "rock music")
    assert rock["n_returned"] == 3
    assert [hit["track_id"] for hit in rock["topk"]] == ["t_jazz", "t_rock2"]
    assert [hit["relevant"] for hit in rock["topk"]] == [False, True]
    assert (rock["precision_at_k"], rock["reciprocal_rank"]) == (0.5, 0.5)


def test_a_failure_an_empty_answer_and_an_unruled_query_stay_apart():
    out, _ = _evaluate()
    jazz, metal, mood = (_entry(out, q) for q in ("jazz", "metal", "melancholic"))
    assert (jazz["outcome"], jazz["scored"]) == ("http_error", False)
    assert jazz["error"].startswith("HTTP 503")
    assert (metal["outcome"], metal["scored"], metal["precision_at_k"]) == ("empty", True, 0.0)
    assert (mood["outcome"], mood["scored"]) == ("ok", False)
    overall = out["overall"]
    assert overall["n_queries"] == 2
    assert overall["mean_p_at_k"] == 0.25
    assert overall["outcomes"] == {"ok": 2, "http_error": 1, "empty": 1}
    assert overall["unscored_without_rule"] == 1


def test_a_run_records_how_to_reproduce_it_and_no_address_or_path():
    out, fake = _evaluate()
    run = out["run"]
    assert (run["source"], run["k"], run["library_tracks"]) == ("localfiles", 2, 3)
    assert run["server"]["server_version"] == "5.25.1"
    assert run["server"]["settings"] == {"ai_search.max_results": 20}
    assert "started" in run and "finished" in run
    text = json.dumps(out)
    assert "127.0.0.1" not in text and fake.url not in text


def test_analysis_reads_only_the_scored_queries(tmp_path):
    out, _ = _evaluate()
    path = tmp_path / "results.endpoint.json"
    path.write_text(json.dumps(out), encoding="utf-8")
    doc, schema = analyze.load_results(str(path))
    assert schema == "endpoint"
    assert [(cat, q, rel, n_rel) for cat, q, rel, n_rel, _, _ in analyze.iter_query_records(doc, schema)] == [
        ("genre", "rock music", 2, 1), ("genre", "metal", 0, 0),
    ]
