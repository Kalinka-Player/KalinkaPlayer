"""The review sheet, the judgments kept from it and the scores made of them."""

import csv
import json
import math

import pytest

import smart_search_review as ssr
from fake_kalinka import EMPTY_LIST, FakeKalinka, Reply, card, track

SOURCE = "localfiles"


def tid(name):
    return f"kalinka:{SOURCE}:track:{name}"


def ranked(*names, titles=None):
    titles = titles or {}
    return [ssr.RankedTrack(rank, tid(name), titles.get(name, name.upper()), "Artist", "Album")
            for rank, name in enumerate(names, start=1)]


def answer(query, *names, outcome=None, error="", titles=None):
    tracks = ranked(*names, titles=titles)
    return ssr.SearchAnswer(query, outcome or (ssr.OK if tracks else ssr.EMPTY), tracks, 100.0, error)


def write_and_read(tmp_path, rows, edit=None, delimiter=","):
    path = tmp_path / "review.csv"
    ssr.write_sheet(path, rows)
    if edit:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            table = list(csv.DictReader(handle))
        for row in table:
            edit(row)
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=ssr.COLUMNS, delimiter=delimiter)
            writer.writeheader()
            writer.writerows(table)
    return ssr.read_sheet(path)


def rate(ratings):
    """An edit giving each (query_id, rank) its rating, as a tester would."""
    def edit(row):
        key = (row["query_id"], row["rank"])
        if key in ratings:
            row["rating"] = ratings[key]
    return edit


def test_precision_counts_the_slots_a_short_list_left_empty():
    assert ssr.precision_at_k([2, 0, 1], 10) == pytest.approx(0.2)
    assert ssr.precision_at_k([], 10) == 0.0


def test_reciprocal_rank_is_that_of_the_first_relevant_result_within_k():
    assert ssr.reciprocal_rank([0, 0, 1, 2], 10) == pytest.approx(1 / 3)
    assert ssr.reciprocal_rank([0, 0, 1], 2) == 0.0


def test_ndcg_grades_the_ranking_against_the_best_one_possible():
    gains, ideal = [1, 2, 0], [2, 1, 1]
    expected = (1 + 3 / math.log2(3)) / (3 + 1 / math.log2(3) + 1 / 2)
    assert ssr.ndcg_at_k(gains, ideal, 3) == pytest.approx(expected)
    assert ssr.ndcg_at_k([2, 1], [2, 1], 10) == pytest.approx(1.0)


def test_ndcg_has_no_value_when_nothing_relevant_is_known():
    assert ssr.ndcg_at_k([0, 0], [0, 0], 10) is None


@pytest.mark.parametrize("cell, rating", [
    ("", None), ("  ", None), ("0", 0), ("1", 1), ("2", 2), (" 2 ", 2), ("2.0", 2), ("1,0", 1),
])
def test_a_rating_cell_is_read_as_0_1_2_or_unrated(cell, rating):
    assert ssr.parse_rating(cell) == (rating, None)


@pytest.mark.parametrize("cell", ["3", "-1", "1.5", "yes", "nan", "inf"])
def test_a_rating_that_is_not_one_is_named_and_left_unrated(cell):
    rating, wrong = ssr.parse_rating(cell)
    assert rating is None and cell in wrong


def test_the_sheet_round_trips_unicode_quotes_commas_and_line_breaks(tmp_path):
    titles = {"a": 'Кино — "Группа крови", live', "b": "Line one\nline two", "c": "日本の歌"}
    rows = ssr.sheet_rows([answer("сад; дождь", "a", "b", "c", titles=titles)], SOURCE, 10,
                          ssr.Judgments())
    [query], problems = write_and_read(tmp_path, rows)
    assert problems == []
    assert query.query == "сад; дождь"
    assert [r.title for r in query.results] == [titles["a"], titles["b"], titles["c"]]
    assert [r.rank for r in query.results] == [1, 2, 3]
    assert [r.track_id for r in query.results] == [tid("a"), tid("b"), tid("c")]


def test_the_sheet_opens_as_utf8_in_a_spreadsheet(tmp_path):
    path = tmp_path / "review.csv"
    ssr.write_sheet(path, ssr.sheet_rows([answer("q", "a")], SOURCE, 10, ssr.Judgments()))
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")


def test_only_the_first_k_results_are_put_up_for_rating(tmp_path):
    rows = ssr.sheet_rows([answer("q", *"abcdefghijkl")], SOURCE, 10, ssr.Judgments())
    assert [row["rank"] for row in rows if row["kind"] == ssr.RESULT] == list(range(1, 11))


def test_no_results_a_failure_and_a_zero_rating_stay_distinct(tmp_path):
    answers = [
        answer("rated", "a", "b"),
        answer("nothing"),
        answer("broken", outcome=ssr.HTTP_ERROR, error="HTTP 503 Service Unavailable"),
    ]
    rows = ssr.sheet_rows(answers, SOURCE, 10, ssr.Judgments())
    queries, problems = write_and_read(tmp_path, rows, rate({("q1", "1"): "0"}))
    rated, nothing, broken = queries
    assert [r.rating for r in rated.results] == [0, None]
    assert (nothing.kind, nothing.results) == (ssr.NO_RESULTS, [])
    assert (broken.kind, broken.error) == (ssr.FAILED, "HTTP 503 Service Unavailable")
    assert problems == []


def test_a_sheet_saved_with_semicolons_reads_the_same(tmp_path):
    rows = ssr.sheet_rows([answer("q", "a", "b")], SOURCE, 10, ssr.Judgments())
    [query], _ = write_and_read(tmp_path, rows, rate({("q1", "2"): "2"}), delimiter=";")
    assert [r.rating for r in query.results] == [None, 2]


def test_rows_sorted_in_the_spreadsheet_are_read_back_in_rank_order(tmp_path):
    path = tmp_path / "review.csv"
    rows = [r for r in ssr.sheet_rows([answer("q", "a", "b", "c")], SOURCE, 10, ssr.Judgments())
            if r["kind"] == ssr.RESULT]
    ssr.write_sheet(path, list(reversed(rows)))
    [query], _ = ssr.read_sheet(path)
    assert [r.rank for r in query.results] == [1, 2, 3]


def test_a_sheet_that_is_not_utf8_says_how_to_save_it(tmp_path):
    path = tmp_path / "review.csv"
    path.write_bytes(",".join(ssr.COLUMNS).encode() + b"\nq1,caf\xe9,1,2,,,,,t,result,,localfiles\n")
    with pytest.raises(ssr.ReviewError, match="UTF-8"):
        ssr.read_sheet(path)


def test_a_sheet_without_the_reviews_columns_is_refused(tmp_path):
    path = tmp_path / "review.csv"
    path.write_text("query,rating\nq,2\n", encoding="utf-8")
    with pytest.raises(ssr.ReviewError, match="header"):
        ssr.read_sheet(path)


def test_every_problem_in_a_sheet_is_reported_and_none_stops_the_read(tmp_path):
    def edit(row):
        if row["rank"] == "1":
            row["rating"] = "great"
        if row["rank"] == "2":
            row["kind"] = "maybe"
        if row["rank"] == "3":
            row["rank"] = "third"
    rows = ssr.sheet_rows([answer("q", "a", "b", "c", "d")], SOURCE, 10, ssr.Judgments())
    [query], problems = write_and_read(tmp_path, rows, edit)
    assert [r.rank for r in query.results] == [1, 4]
    assert query.results[0].rating is None
    assert len(problems) == 3
    assert any("'great'" in p for p in problems)
    assert any("unknown kind" in p for p in problems)
    assert any("'third'" in p for p in problems)


def test_a_track_returned_twice_is_marked_and_rated_once(tmp_path):
    rows = ssr.sheet_rows([answer("q", "a", "b", "a")], SOURCE, 10, ssr.Judgments())
    assert rows[2]["note"] == "same track as rank 1"
    [query], problems = write_and_read(tmp_path, rows, rate({("q1", "3"): "2"}))
    assert [(r.rank, r.repeat_of, r.rating) for r in query.results] == [
        (1, None, 2), (2, None, None), (3, 1, None),
    ]
    assert problems == []


def test_a_track_rated_differently_twice_keeps_its_first_rating_and_says_so(tmp_path):
    rows = ssr.sheet_rows([answer("q", "a", "a")], SOURCE, 10, ssr.Judgments())
    [query], problems = write_and_read(tmp_path, rows, rate({("q1", "1"): "2", ("q1", "2"): "0"}))
    assert query.results[0].rating == 2
    assert len(problems) == 1 and "counts" in problems[0]


def test_a_repeat_is_the_later_rank_however_the_rows_were_sorted(tmp_path):
    path = tmp_path / "review.csv"
    rows = [r for r in ssr.sheet_rows([answer("q", "a", "b", "a")], SOURCE, 10, ssr.Judgments())
            if r["kind"] == ssr.RESULT]
    rows[2]["rating"] = "1"
    ssr.write_sheet(path, list(reversed(rows)))
    [query], problems = ssr.read_sheet(path)
    assert [(r.rank, r.repeat_of, r.rating) for r in query.results] == [
        (1, None, 1), (2, None, None), (3, 1, None),
    ]
    assert problems == []


def test_two_tracks_with_the_same_title_are_rated_apart(tmp_path):
    titles = {"a": "Intro", "b": "Intro"}
    rows = ssr.sheet_rows([answer("q", "a", "b", titles=titles)], SOURCE, 10, ssr.Judgments())
    [query], _ = write_and_read(tmp_path, rows, rate({("q1", "1"): "2", ("q1", "2"): "0"}))
    judgments = ssr.Judgments()
    ssr.merge_sheet([query], judgments, "run", [])
    assert judgments.get(SOURCE, "q", tid("a")).rating == 2
    assert judgments.get(SOURCE, "q", tid("b")).rating == 0


def _expect(**cells):
    def edit(row):
        if row["kind"] == ssr.MISSING and not row["title"]:
            row.update(cells)
    return edit


def test_an_expected_track_without_a_rating_counts_as_clearly_relevant(tmp_path):
    rows = ssr.sheet_rows([answer("q", "a")], SOURCE, 10, ssr.Judgments())
    [query], _ = write_and_read(tmp_path, rows, _expect(title="Wanted", artist="Someone"))
    assert [(e.title, e.rating) for e in query.expected] == [("Wanted", 2)]
    judgments = ssr.Judgments()
    ssr.merge_sheet([query], judgments, "run", [])
    [kept] = judgments.for_query(SOURCE, "q")
    assert (kept.track_id, kept.title, kept.rating, kept.origin) == ("", "Wanted", 2, ssr.EXPECTED)


def test_an_expected_track_rated_0_is_ignored_with_a_problem(tmp_path):
    rows = ssr.sheet_rows([answer("q", "a")], SOURCE, 10, ssr.Judgments())
    [query], problems = write_and_read(tmp_path, rows, _expect(title="Wanted", rating="0"))
    assert query.expected == [] and len(problems) == 1


def test_an_expected_track_with_an_unreadable_rating_is_left_out_and_said_so(tmp_path):
    rows = ssr.sheet_rows([answer("q", "a")], SOURCE, 10, ssr.Judgments())
    [query], problems = write_and_read(tmp_path, rows, _expect(title="Wanted", rating="lots"))
    assert query.expected == []
    assert problems == ["line 3: rating 'lots' is not 0, 1 or 2, expected track left out"]


def test_an_expected_track_by_its_id_is_kept_under_that_id(tmp_path):
    rows = ssr.sheet_rows([answer("q", "a")], SOURCE, 10, ssr.Judgments())
    [query], _ = write_and_read(tmp_path, rows, _expect(track_id="track_zz", rating="1"))
    judgments = ssr.Judgments()
    ssr.merge_sheet([query], judgments, "run", [])
    assert judgments.get(SOURCE, "q", tid("track_zz")).rating == 1


def test_an_expected_title_that_fits_two_results_is_not_matched_silently(tmp_path):
    titles = {"a": "Intro", "b": "Intro"}
    rows = ssr.sheet_rows([answer("q", "a", "b", titles=titles)], SOURCE, 10, ssr.Judgments())
    [query], problems = write_and_read(tmp_path, rows, _expect(title="intro"))
    judgments = ssr.Judgments()
    ssr.merge_sheet([query], judgments, "run", problems)
    assert any("ranks 1, 2" in p for p in problems)
    assert judgments.get(SOURCE, "q", tid("a")) is None
    assert judgments.get(SOURCE, "q", tid("b")) is None


def test_an_expected_title_that_fits_one_result_is_counted_there_and_said_so(tmp_path):
    titles = {"a": "Intro", "b": "Outro"}
    rows = ssr.sheet_rows([answer("q", "a", "b", titles=titles)], SOURCE, 10, ssr.Judgments())
    [query], problems = write_and_read(tmp_path, rows, _expect(title="OUTRO"))
    judgments = ssr.Judgments()
    ssr.merge_sheet([query], judgments, "run", problems)
    assert judgments.get(SOURCE, "q", tid("b")).rating == 2
    assert any("rank 2" in p for p in problems)


def test_a_later_rating_replaces_an_earlier_one_and_is_counted_as_a_change():
    judgments = ssr.Judgments()
    first = ssr.Judgment(SOURCE, "Calm  Piano", tid("a"), 1)
    assert judgments.record(first) == "added"
    assert judgments.record(ssr.Judgment(SOURCE, "calm piano", tid("a"), 1)) == "same"
    assert judgments.record(ssr.Judgment(SOURCE, "calm piano", tid("a"), 2)) == "changed"
    assert judgments.record(ssr.Judgment(SOURCE, "calm piano", tid("a"), 0), overwrite=False) == "same"
    assert judgments.get(SOURCE, "CALM PIANO", tid("a")).rating == 2


def test_judgments_are_kept_per_source():
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "q", tid("a"), 2)])
    assert judgments.get("jamendo", "q", tid("a")) is None


def test_judgments_survive_a_save_and_load(tmp_path):
    path = tmp_path / "judgments.json"
    kept = [ssr.Judgment(SOURCE, "грусть", tid("a"), 2, "Песня", comment="yes"),
            ssr.Judgment(SOURCE, "грусть", "", 1, "Wanted", origin=ssr.EXPECTED)]
    ssr.Judgments(kept).save(path)
    loaded = ssr.Judgments.load(path)
    assert len(loaded) == 2
    assert loaded.get(SOURCE, "грусть", tid("a")).comment == "yes"
    assert json.loads(path.read_text(encoding="utf-8"))["format"] == "kalinka-search-judgments"


def test_a_file_that_is_not_judgments_is_refused(tmp_path):
    path = tmp_path / "judgments.json"
    path.write_text('{"something": []}', encoding="utf-8")
    with pytest.raises(ssr.ReviewError):
        ssr.Judgments.load(path)


def test_a_blank_rating_never_erases_an_earlier_one(tmp_path):
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "q", tid("a"), 2)])
    rows = ssr.sheet_rows([answer("q", "a")], SOURCE, 10, judgments)
    [query], _ = write_and_read(tmp_path, rows, rate({("q1", "1"): ""}))
    ssr.merge_sheet([query], judgments, "run", [])
    assert judgments.get(SOURCE, "q", tid("a")).rating == 2


def _scored(results, judgments, k=10, kind=ssr.RESULT):
    query = ssr.SheetQuery("q1", "q", SOURCE, kind=kind, results=results)
    return ssr.score_query(query, judgments, k)


def _result(rank, name, repeat_of=None):
    return ssr.SheetResult(rank, tid(name), name, "", "", None, "", repeat_of)


def test_a_fully_rated_query_is_complete_and_scores_once():
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "q", tid("a"), 0),
                               ssr.Judgment(SOURCE, "q", tid("b"), 2)])
    score = _scored([_result(1, "a"), _result(2, "b")], judgments)
    assert score.complete and score.low == score.high
    assert (score.low.precision, score.low.reciprocal_rank, score.low.hit) == (0.1, 0.5, 1.0)
    assert (score.rated, score.unrated) == (2, 0)


def test_unrated_results_are_scored_both_ways_and_never_silently_as_irrelevant():
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "q", tid("a"), 0)])
    score = _scored([_result(1, "a"), _result(2, "b")], judgments)
    assert not score.complete
    assert (score.low.precision, score.high.precision) == (0.0, 0.1)
    assert (score.low.hit, score.high.hit) == (0.0, 1.0)


def test_a_repeated_track_adds_nothing_and_needs_no_rating():
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "q", tid("a"), 2)])
    score = _scored([_result(1, "a"), _result(2, "a", repeat_of=1)], judgments)
    assert score.complete and score.low.precision == pytest.approx(0.1)


def test_a_known_relevant_track_that_was_not_returned_lowers_ndcg():
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "q", tid("a"), 1),
                               ssr.Judgment(SOURCE, "q", "", 2, "Wanted", origin=ssr.EXPECTED)])
    score = _scored([_result(1, "a")], judgments)
    assert score.low.ndcg == pytest.approx(1 / (3 + 1 / math.log2(3)))


def test_no_results_scores_zero_and_a_failure_scores_nothing():
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "q", "", 2, "Wanted", origin=ssr.EXPECTED)])
    empty = _scored([], judgments, kind=ssr.NO_RESULTS)
    assert empty.complete and (empty.low.precision, empty.low.ndcg) == (0.0, 0.0)
    failed = _scored([], judgments, kind=ssr.FAILED)
    assert failed.low is None and not failed.complete


def test_a_later_run_reuses_ratings_and_flags_what_is_new(tmp_path):
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "Calm piano", tid("a"), 2),
                               ssr.Judgment(SOURCE, "calm piano", "", 2, "Wanted", origin=ssr.EXPECTED)])
    rows = ssr.sheet_rows([answer("calm  piano", "c", "a")], SOURCE, 10, judgments)
    notes = [(row["kind"], row.get("track_id", ""), row.get("rating", ""), row["note"]) for row in rows]
    assert notes == [
        (ssr.RESULT, tid("c"), "", "new: please rate"),
        (ssr.RESULT, tid("a"), 2, "rated before"),
        (ssr.MISSING, "", 2, "expected earlier, not in these results"),
        (ssr.MISSING, "", "", "optional: a track you expected but did not get"),
    ]


def _review(tmp_path, name, answers, ratings, judgments, k=10):
    queries, problems = write_and_read(tmp_path, ssr.sheet_rows(answers, SOURCE, k, judgments),
                                       rate(ratings))
    run = {"k": k, "source": SOURCE, "server": {"server_version": name},
           "queries": [{"query": a.query, "outcome": a.outcome, "latency_ms": a.latency_ms}
                       for a in answers]}
    return ssr.Review(name, queries, run, problems)


def test_releases_are_compared_only_on_queries_rated_in_full_in_both(tmp_path):
    judgments = ssr.Judgments()
    before = _review(tmp_path, "5.24", [answer("one", "a", "b"), answer("two", "x", "y")],
                     {("q1", "1"): "0", ("q1", "2"): "2", ("q2", "1"): "2"}, judgments)
    ssr.merge_sheet(before.queries, judgments, before.name, [])
    after = _review(tmp_path, "5.25", [answer("one", "b", "a"), answer("two", "z", "x")],
                    {}, judgments)
    text = ssr.report_text(after, judgments, before)
    comparison = text[text.index("## Compared with 5.24"):]
    assert "comparable, with every one of the first 10 results rated in both: 1" in comparison
    assert "| P@10 | 0.10 | 0.10 | +0.00 |" in comparison
    assert "| MRR | 0.50 | 1.00 | +0.50 |" in comparison
    assert "| one | 0.10 → 0.10 |" in comparison
    assert "| 1 | 1 | 0 (0) | 0 |" in comparison
    assert "| two |" in comparison and "| 1 (1) | 1 |" in comparison


def test_a_report_shows_coverage_and_holds_no_address(tmp_path):
    judgments = ssr.Judgments()
    review = _review(tmp_path, "run", [answer("one", "a", "b"), answer("none"),
                                       answer("bad", outcome=ssr.TIMEOUT, error="no answer within 60 s")],
                     {("q1", "1"): "2"}, judgments)
    ssr.merge_sheet(review.queries, judgments, review.name, review.problems)
    text = ssr.report_text(review, judgments)
    assert "3 asked · 1 with results · 1 with no results · 1 failed" in text
    assert "Results rated: 1 of 2 (50%)" in text
    assert "| bad | failed: no answer within 60 s |" in text
    assert "| none | none | 0/0 | 0.00 |" in text


def test_run_then_report_against_a_server(tmp_path, capsys):
    def search(params):
        if params["query"] == ["broken"]:
            return Reply({"detail": "x"}, status=503)
        if params["query"] == ["nothing"]:
            return Reply(EMPTY_LIST)
        return Reply(card(track(tid("a"), "Song A", "Ann", "LP"), track(tid("b"), "Song B", "Bo", "EP")))

    routes = {
        "/ai_search": search,
        "/server/version": Reply({"server_version": "5.25.1", "api_version": "0.29"}),
        "/server/config": Reply({"values": {
            "base_config.search.ai_suggestions_limit": 20,
            "input_modules.localfiles.ai_search.model_dir": "/secret/models",
        }}),
    }
    queries = tmp_path / "queries.txt"
    queries.write_text("﻿# mine\ncalm piano\n\nCalm  Piano\nnothing\nbroken\n", encoding="utf-8")
    with FakeKalinka(routes) as fake:
        assert ssr.main(["run", "--server", fake.url, "--queries", str(queries),
                         "--out", str(tmp_path)]) == 0
    assert [p["query"] for p in fake.searches()] == [["music"], ["calm piano"], ["nothing"], ["broken"]]
    [sheet] = tmp_path.glob("review-*.csv")
    record_text = sheet.with_suffix(".json").read_text(encoding="utf-8")
    assert "127.0.0.1" not in record_text and "/secret" not in record_text
    record = json.loads(record_text)
    assert record["server"]["server_version"] == "5.25.1"
    assert [q["outcome"] for q in record["queries"]] == [ssr.OK, ssr.EMPTY, ssr.HTTP_ERROR]

    with sheet.open(encoding="utf-8-sig", newline="") as handle:
        table = list(csv.DictReader(handle))
    for row in table:
        if row["kind"] == ssr.RESULT:
            row["rating"] = {"1": "2", "2": "x"}[row["rank"]]
    with sheet.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=ssr.COLUMNS)
        writer.writeheader()
        writer.writerows(table)

    assert ssr.main(["report", str(sheet)]) == 0
    report = sheet.with_name(f"{sheet.stem}-report.md").read_text(encoding="utf-8")
    assert "Server 5.25.1 (API 0.29)" in report
    assert "`search.ai_suggestions_limit=20`" in report
    assert "rating 'x' is not 0, 1 or 2" in report
    kept = json.loads((tmp_path / "judgments.json").read_text(encoding="utf-8"))["judgments"]
    assert [(j["query"], j["track_id"], j["rating"]) for j in kept] == [("calm piano", tid("a"), 2)]


def test_a_server_that_cannot_be_reached_writes_no_sheet(tmp_path, capsys):
    assert ssr.main(["run", "--server", "http://127.0.0.1:9", "--out", str(tmp_path),
                     "--timeout", "2"]) == 1
    assert "Could not reach Kalinka" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_a_run_never_overwrites_an_earlier_one(tmp_path):
    (tmp_path / "review-x.csv").write_text("", encoding="utf-8")
    assert ssr._unique_stem(tmp_path, "review-x") == "review-x-2"


def test_an_expected_track_named_by_metadata_counts_once_when_a_later_run_returns_it(tmp_path):
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "piano", "", 2, "Clair de Lune", "Debussy",
                                            origin=ssr.EXPECTED)])
    rows = ssr.sheet_rows([ssr.SearchAnswer("piano", ssr.OK, [
        ssr.RankedTrack(1, tid("cdl"), "Clair de Lune", "Debussy", "Suite"),
        ssr.RankedTrack(2, tid("x"), "Other", "Someone", "LP"),
    ], 10.0)], SOURCE, 10, judgments)
    assert [(r["kind"], r.get("rating", ""), r["note"]) for r in rows] == [
        (ssr.RESULT, 2, "expected earlier, now returned"),
        (ssr.RESULT, "", "new: please rate"),
        (ssr.MISSING, "", "optional: a track you expected but did not get"),
    ]
    [query], problems = write_and_read(tmp_path, rows, rate({("q1", "2"): "0"}))
    ssr.merge_sheet([query], judgments, "run2", problems)
    assert [(j.track_id, j.rating) for j in judgments.for_query(SOURCE, "piano")] == [
        (tid("cdl"), 2), (tid("x"), 0),
    ]
    assert ssr.score_query(query, judgments, 10).low.ndcg == pytest.approx(1.0)


def test_an_expected_track_rated_already_under_its_id_keeps_that_rating():
    judgments = ssr.Judgments([
        ssr.Judgment(SOURCE, "q", "", 2, "Song", origin=ssr.EXPECTED),
        ssr.Judgment(SOURCE, "q", tid("s"), 1, "Song"),
    ])
    judgments.settle_expected(SOURCE, "q", [ssr.RankedTrack(1, tid("s"), "Song", "", "")])
    assert [(j.track_id, j.rating) for j in judgments.for_query(SOURCE, "q")] == [(tid("s"), 1)]


def test_an_expected_track_that_fits_several_results_stays_listed_and_says_why():
    judgments = ssr.Judgments([ssr.Judgment(SOURCE, "q", "", 2, "Intro", origin=ssr.EXPECTED)])
    rows = ssr.sheet_rows([answer("q", "a", "b", titles={"a": "Intro", "b": "Intro"})],
                          SOURCE, 10, judgments)
    assert rows[2]["note"] == "expected earlier; fits several results, add its track_id"
    assert len(judgments.for_query(SOURCE, "q")) == 1


def test_problems_never_quote_a_track_title(tmp_path):
    titles = {"a": "Private Song", "b": "Private Song", "c": "Other Song"}
    rows = ssr.sheet_rows([answer("q", "a", "b", "c", titles=titles)], SOURCE, 10, ssr.Judgments())

    def edit(row):
        if row["kind"] == ssr.MISSING:
            row.update(title="Private Song")
    [query], problems = write_and_read(tmp_path, rows, edit)
    query.expected.append(ssr.SheetExpected(99, "", "Other Song", "", "", 2, ""))
    ssr.merge_sheet([query], ssr.Judgments(), "run", problems)
    assert len(problems) == 2
    assert not any("Song" in p for p in problems)


def test_a_cell_a_spreadsheet_would_run_as_a_formula_is_written_as_text(tmp_path):
    path = tmp_path / "review.csv"
    hostile = ssr.RankedTrack(1, tid("a"), '=HYPERLINK("http://x","click")', "-1", "@album")
    ssr.write_sheet(path, ssr.sheet_rows([ssr.SearchAnswer("+q", ssr.OK, [hostile], 1.0)],
                                         SOURCE, 10, ssr.Judgments()))
    with path.open(encoding="utf-8-sig", newline="") as handle:
        first = next(csv.DictReader(handle))
    assert (first["query"], first["title"], first["artist"], first["album"]) == (
        "'+q", '\'=HYPERLINK("http://x","click")', "'-1", "'@album")
    [query], _ = ssr.read_sheet(path)
    assert query.query == "+q"
    assert (query.results[0].title, query.results[0].artist, query.results[0].album) == (
        '=HYPERLINK("http://x","click")', "-1", "@album")


def test_a_queries_file_saved_by_powershell_as_utf16_is_read(tmp_path):
    path = tmp_path / "my_queries.txt"
    path.write_bytes("﻿# mine\r\ncalm piano\r\nгрустная музыка\r\n".encode("utf-16-le"))
    assert ssr.read_queries(path) == ["calm piano", "грустная музыка"]


def test_a_sheet_saved_as_unicode_text_is_read(tmp_path):
    utf8 = tmp_path / "review.csv"
    ssr.write_sheet(utf8, ssr.sheet_rows([answer("сад", "a")], SOURCE, 10, ssr.Judgments()))
    with utf8.open(encoding="utf-8-sig", newline="") as handle:
        table = list(csv.reader(handle))
    table[1][3] = "2"
    unicode_text = tmp_path / "review-unicode.csv"
    lines = "\r\n".join("\t".join(row) for row in table) + "\r\n"
    unicode_text.write_bytes(b"\xff\xfe" + lines.encode("utf-16-le"))
    [query], problems = ssr.read_sheet(unicode_text)
    assert (query.query, query.results[0].rating, problems) == ("сад", 2, [])
