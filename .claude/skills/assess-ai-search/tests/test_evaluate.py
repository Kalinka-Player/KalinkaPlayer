"""Scoring one KNN ranking of the raw vector indexes."""

import evaluate


def test_each_hit_keeps_its_distance_and_the_medians_split_by_relevance():
    library = {
        "a": {"track_id": "a", "album_genre": "rock"},
        "b": {"track_id": "b", "album_genre": "jazz"},
        "c": {"track_id": "c", "album_genre": "rock"},
    }
    query = {"q": "rock music", "rule": {"album_genre_contains": ["rock"]}}
    scored = evaluate.evaluate_query(query, library, [("a", 0.2), ("b", 0.5), ("c", 0.4)], k=2)
    assert [(hit["track_id"], hit["distance"], hit["relevant"]) for hit in scored["topk"]] == [
        ("a", 0.2, True), ("b", 0.5, False),
    ]
    assert (scored["rel_distance_med"], scored["nonrel_distance_med"]) == (0.2, 0.5)
    assert (scored["query"], scored["precision_at_k"], scored["total_relevant"]) == ("rock music", 0.5, 2)
