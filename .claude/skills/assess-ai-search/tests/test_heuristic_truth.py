"""Metadata relevance rules and the heuristic scores made of them."""

import json
from pathlib import Path

import pytest

import heuristic_truth as truth

QUERIES = Path(__file__).resolve().parents[1] / "queries.json"


def track(track_id, genre="", year=None, artist="", labels=()):
    return {"track_id": track_id, "album_genre": genre, "year": year, "artist": artist,
            "artist_labels": list(labels), "title": track_id}


def test_every_rule_in_the_query_set_is_one_this_harness_reads():
    doc = json.loads(QUERIES.read_text(encoding="utf-8"))
    rules = [q["rule"] for c in doc["categories"] for q in c["queries"]]
    for rule in rules:
        truth.check_rule(rule)
    assert any(rule is None for rule in rules)


def test_a_rule_naming_a_retired_predicted_tag_field_is_refused():
    with pytest.raises(ValueError, match="pred_top_genre_in"):
        truth.check_rule({"pred_top_genre_in": ["rock"], "album_genre_contains": ["rock"]})
    with pytest.raises(ValueError, match="danceability_min"):
        truth.check_rule({"danceability_min": 0.5})


def test_year_bounds_are_one_check_even_in_an_or_rule():
    rule = {"year_min": 1980, "year_max": 1989, "artist_label_in": ["synth"]}
    assert truth.is_relevant(track("a", year=1984), rule)
    assert not truth.is_relevant(track("b", year=1995), rule)
    assert not truth.is_relevant(track("c", year=1975), rule)
    assert truth.is_relevant(track("d", year=1995, labels=["synth"]), rule)


def test_an_and_rule_needs_every_check():
    rule = {"year_min": 1980, "year_max": 1989, "artist_label_in": ["synth"], "_combine": "AND"}
    assert truth.is_relevant(track("a", year=1984, labels=["synth"]), rule)
    assert not truth.is_relevant(track("b", year=1984), rule)
    assert not truth.is_relevant(track("c", labels=["synth"]), rule)


def test_album_genre_matches_a_substring_and_artist_an_exact_name():
    assert truth.is_relevant(track("a", genre="progressive rock"), {"album_genre_contains": ["prog"]})
    assert truth.is_relevant(track("a", artist="Кино"), {"artist_in": ["кино"]})
    assert not truth.is_relevant(track("a", artist="Кино и Цой"), {"artist_in": ["кино"]})


def test_coverage_is_the_share_of_the_library_a_rule_can_decide():
    library = [track("a", genre="rock"), track("b", genre="jazz"), track("c"), track("d", labels=["rock"])]
    assert truth.truth_coverage({"album_genre_contains": ["rock"], "artist_label_in": ["rock"]},
                                library) == 0.5
    assert truth.truth_coverage({"artist_label_in": ["rock"]}, library) == 0.25
    assert truth.truth_coverage({"artist_in": ["x"]}, library) == 0.0


def test_standard_recall_is_given_only_where_the_relevant_set_is_complete():
    library = {t["track_id"]: t for t in
               [track("a", genre="rock"), track("b", genre="rock"), track("c", genre="jazz")]}
    rule = {"album_genre_contains": ["rock"]}
    scored = truth.score_query(rule, ["a", "c"], library, k=10)
    assert scored["truth_coverage"] == 1.0
    assert scored["recall_at_k"] == 0.5
    assert scored["capped_recall_at_k"] == 0.5
    assert scored["precision_at_k"] == pytest.approx(0.1)
    assert (scored["hit"], scored["reciprocal_rank"]) == (True, 1.0)

    library["d"] = track("d")
    sparse = truth.score_query(rule, ["a", "c"], library, k=10)
    assert sparse["truth_coverage"] == 0.75
    assert sparse["recall_at_k"] is None
    assert sparse["capped_recall_at_k"] == 0.5


def test_a_returned_track_the_ground_truth_lacks_is_counted_not_hidden():
    library = {"a": track("a", genre="rock")}
    scored = truth.score_query({"album_genre_contains": ["rock"]}, ["zz", "a"], library, k=10)
    assert scored["unknown_ids"] == 1
    assert [hit["relevant"] for hit in scored["topk"]] == [False, True]
    assert scored["reciprocal_rank"] == 0.5


def test_aggregate_averages_recall_only_over_the_queries_that_have_it():
    per_query = [
        {"precision_at_k": 0.2, "hit": True, "reciprocal_rank": 1.0,
         "capped_recall_at_k": 0.5, "recall_at_k": 0.4},
        {"precision_at_k": 0.0, "hit": False, "reciprocal_rank": 0.0,
         "capped_recall_at_k": 0.0, "recall_at_k": None},
    ]
    summary = truth.aggregate(per_query)
    assert summary["mean_p_at_k"] == pytest.approx(0.1)
    assert summary["hit_rate"] == 0.5
    assert summary["mean_recall_at_k"] == 0.4
    assert summary["n_queries_with_recall"] == 1
    assert truth.aggregate([]) == {"n_queries": 0}
