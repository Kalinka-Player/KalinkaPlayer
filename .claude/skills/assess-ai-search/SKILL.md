---
name: assess-ai-search
description: Measure precision / recall / MRR of Kalinka's CLAP-backed `ai_search` (Smart Search) against the local `localfiles.db`, or against human ratings. Use when the user asks to "evaluate the AI search", "benchmark CLAP", "check semantic-search quality", "measure retrieval precision/recall", compare Smart Search between releases, or wants improvement suggestions for the embedding-based search. Builds metadata ground truth (album genre tags, release years, curated artist labels; never model predictions), scores both the raw vector indexes and the live `/ai_search` endpoint, links to the manual relevance review for human judgments, and writes a Markdown report under `tmp/ai_search_eval/`.
---

# assess-ai-search

Smart Search in `kalinka-plugin-localfiles` answers a query in three steps (`searcher/searcher.py`, `_do_search`):

1. **Facet filter.** If the query names a decade or an origin ("70s rock", "italian pop") that the library can tell, both legs below only consider tracks from that decade or origin.
2. **CLAP KNN.** The query is encoded by the CLAP text tower and matched against `vec_tracks_clap`, the audio embeddings, keeping `ai_search.knn_candidate_limit` candidates.
3. **Mood blend.** When the query implies a mood (`ai_search.mood.*`), the tracks closest to its target valence/arousal join the candidates, and the score becomes `(1 − w)·clap + w·mood` with `w = mood.weight × confidence`.

The server returns the first `ai_search.max_results` of that ranking. There is no FTS leg, no genre re-rank weight and no AutoTagger: `tracks.tags_predicted` is retired.

## Which tool answers which question

| You want to know… | Use | Ground truth |
|---|---|---|
| Is the CLAP retrieval **model** good? A stable yardstick for model, encoder and ranking changes | [`mtg_jamendo/`](mtg_jamendo/README.md), [`benchmarks/sdd`](../../../benchmarks/sdd/RUNBOOK.md) (captions and mood suites), [`benchmarks/smart-search/model-comparison`](../../../benchmarks/smart-search/model-comparison/README.md) | human-curated dataset tags and captions, independent of any library |
| How good is search on **this** library, with its coverage and metadata? | the per-library harness below | metadata heuristics: a conservative floor, reliable only on a well-tagged library |
| Do people find the results relevant, and did a release make them better? | [`benchmarks/smart-search/relevance-review`](../../../benchmarks/smart-search/relevance-review/README.md) | human ratings 0/1/2, reused across releases |

Keep these apart in every report. Heuristic metadata truth is never mixed with human judgments, and a model's own predictions (the V/A mood values, the CLAP vectors) are never used as truth.

---

## Per-library harness

It assumes:

- The DB is at `~/kalinka/var/lib/kalinka/localfiles.db`, the dev-run active DB. A stale copy may linger at `~/kalinka/localfiles.db`. Override with `KALINKA_DB`.
- For `tools/evaluate.py` only: the embeddings are computed, and the **ONNX** CLAP text encoder (`clap_text_encoder_int8.onnx`, `clap_tokenizer.json`) is in `KALINKA_MODEL_DIR` (default `~/kalinka/models`). This is mandatory, because the stored vectors are ONNX-encoded (see the caveats below).
- For `tools/evaluate_endpoint.py` only: a running server whose `localfiles.db` is the one the ground truth was built from. The track IDs must match. If they don't, the run warns about unknown IDs.

`tools/evaluate.py` measures the raw vector indexes (`vec_tracks_clap` audio, `vec_tracks_clap_text` text) without the facet filter or the mood blend. `tools/evaluate_endpoint.py` measures what a listener gets, through the public API.

### 1. Sanity-check the DB

```bash
sqlite3 "${KALINKA_DB:-$HOME/kalinka/var/lib/kalinka/localfiles.db}" "
SELECT
  (SELECT COUNT(*) FROM tracks) AS tracks,
  (SELECT COUNT(*) FROM tracks WHERE embedding_clap_audio IS NOT NULL) AS audio_embedded,
  (SELECT COUNT(*) FROM tracks WHERE mood_valence IS NOT NULL) AS mood_scored,
  (SELECT COUNT(*) FROM tracks t JOIN albums al ON al.id = t.album_id
     WHERE COALESCE(al.genre, '') != '') AS with_album_genre,
  (SELECT COUNT(*) FROM tracks t JOIN albums al ON al.id = t.album_id
     WHERE COALESCE(al.original_year, t.recording_year, al.year) IS NOT NULL) AS with_year,
  (SELECT COUNT(*) FROM vec_tracks_clap) AS vec_audio_rows;
"
```

If audio-embedding coverage is below 90%, **flag it in the report**: low coverage caps every number mechanically and is the first thing to fix. Genre and year coverage decide how much of the ground truth is complete enough for standard recall.

### 2. Build the ground truth

```bash
python .claude/skills/assess-ai-search/tools/build_ground_truth.py
```

This writes `tmp/ai_search_eval/ground_truth.jsonl`, one record per track, from metadata only. It opens the DB read-only and works on a freshly created schema and on older DBs alike.

```json
{"track_id": "track_…", "title": "…", "artist": "…", "album": "…",
 "album_genre": "progressive rock",      // albums.genre, lowercased
 "year": 1979,                           // original release, else recording, else edition
 "artist_labels": ["rock", "prog rock"], // queries.json → artist_labels
 "has_audio_embedding": true, "has_text_embedding": false}
```

`artist_labels` is a curated map of well-known artists in the developer's library. It exists because `albums.genre` is sparse and dirty. Only add an artist whose canonical genre is unambiguous.

The relevance rules live in `queries.json` and are read by `tools/heuristic_truth.py`: `album_genre_contains`, `artist_label_in`, `artist_in`, `year_min`/`year_max` (one check), and `_combine` (`OR` by default; era rules use `AND`). A query whose relevance no metadata can decide (moods, energy, activities) has `"rule": null`. The harness still asks it and counts it as unscored, and it belongs in a relevance review. A rule naming a retired field (`pred_*`, `mood_cluster_in`, `danceability_*`) is refused rather than silently scored as zero.

### 3. Run the benchmark

```bash
# the raw indexes (needs the ONNX encoder and sqlite-vec)
python .claude/skills/assess-ai-search/tools/evaluate.py --k 10 --indexes audio,text \
  --out tmp/ai_search_eval/results.json

# the live endpoint (standard library only; a dev server is `make dev-run`)
python .claude/skills/assess-ai-search/tools/evaluate_endpoint.py \
  --server http://localhost:8000 --source localfiles --k 10 \
  --out tmp/ai_search_eval/results.endpoint.json

# lift over random and recall at the ceiling, from either file
python .claude/skills/assess-ai-search/tools/analyze.py --results tmp/ai_search_eval/results.endpoint.json
```

The endpoint run calls `GET /ai_search?query=…&sources=<one source>`. The server decides how many tracks to return (`search.ai_suggestions_limit`, `ai_search.max_results`), and the first K are scored. Its client and parser are the ones in `benchmarks/smart-search/relevance-review/smart_search_review.py`. The run record (`run` in the JSON) holds the server version, the API version, the search settings (numbers and switches only), the source, K, the timestamps and, for every query, its outcome, latency and returned count. It never holds the server address.

Each query gets one **outcome**: `ok`, `empty` (answered with no tracks, scored as zero), `http_error`, `timeout`, `unreachable` or `bad_response`. Failures are counted under `overall.outcomes` and left out of every relevance mean, so a network fault never reads as poor relevance.

Per scored query:

- **P@K:** relevant results in the first K, over K.
- **Hit@K:** whether at least one result is relevant.
- **MRR:** the reciprocal rank of the first relevant result.
- **R-capped@K** (`capped_recall_at_k`): relevant hits over `min(K, relevant in library)`, the share of what K results could have found. It is not recall, and it equals P@K whenever the relevant set has K tracks or more.
- **R@K** (`recall_at_k`): standard recall, hits over all relevant tracks. It is reported only when `truth_coverage`, the share of the library whose metadata lets the rule decide, is at least `--complete-from` (0.9). Otherwise it is `null`. The aggregate gives the number of queries it averages.
- `unknown_ids`: returned tracks missing from the ground truth. A non-zero count means the ground truth is stale.

### 4. Write the report

Write `tmp/ai_search_eval/REPORT.md` from the results JSON:

| Section | Content | Good if |
|---|---|---|
| Run | server version, source, K, settings, outcome counts, median latency | no failures |
| Coverage | embedding, genre and year coverage from step 1 | ≥ 95% embedded |
| Headline | mean P@10, Hit@10, MRR, R-capped@10, R@10 with its n | P@10 ≥ 0.40, Hit@10 ≥ 0.70 |
| By category | one row per category in `queries.json`, scored queries only | |
| Unscored | the `rule: null` queries: point to a relevance review | |
| Top failures and wins | the 10 lowest and highest P@10, with their top-3 hits | |
| Lift | `analyze.py` output: real wins, corpus-skew artifacts, losses | |
| Suggestions | the checklist below, only items the data supports | |

### 5. Suggest improvements

Walk this list and keep only what the numbers support. Leave a heading empty rather than speculate.

**A. Pipeline and coverage**

- [ ] Audio-embedding coverage below 95%: run the embedder to completion before re-evaluating.
- [ ] Mood-scored tracks (`mood_valence`) well below embedded tracks: the V/A backfill is behind.
- [ ] Many `unknown_ids`: rebuild the ground truth from the server's own DB.

**B. Ranking knobs** (`ai_search.knn_candidate_limit`, `ai_search.mood.weight`, `mood.candidates`, `mood.nn_fallback`, `mood.nn_threshold`)

- [ ] Genre and instrument queries do well but mood queries rated by hand do not: look at `mood.weight` and the NN fallback threshold. Measure with the SDD mood suite, not with this harness, because its mood rules are null by design.
- [ ] Era queries miss: check that the facet filter fires (`_within`). A library that knows no years cannot be filtered by decade.

**C. Query understanding**

- [ ] Non-English queries consistently miss: CLAP is English-trained, and the searcher skips non-ASCII queries for CLAP.
- [ ] Compound queries ("calm acoustic") score below their parts: consider splitting and fusing.
- [ ] Negations ("no vocals") fail: CLAP can't represent negation. Document it as a known limitation.

**D. Model**

- [ ] Long-form tracks are often wrong: check how the fragments are taken in `embedder/`.
- [ ] P@10 is low across the board on the MTG-Jamendo or SDD benchmarks, not only here: the model is the limit. See "Developing Smart Search" below.

**E. Methodology**

- [ ] Many queries with `total_relevant == 0`: the library lacks the genre, or the labels are too narrow. Mark them, and don't tune against them.
- [ ] P@10 and Hit@10 disagree wildly: the relevant sets are tiny, so lead with Hit@10.

### Reporting caveats

**Report lift over random.** When one class dominates the library, a query whose rule overlaps it scores a high P@10 for free. A random ranking scores `total_relevant / N` in expectation. Report `lift = P@10 − random`. A query with negative lift does worse than chance, and those are the queries most worth reading. `analyze.py` computes lift from either results file without re-running anything.

**Recall is capped at small K.** With K = 10 and a class of 300 tracks, the most recall can reach is 3%. Use R-capped@K for "how much of what K could find", R@K only where the harness gives it, and `analyze.py`'s recall-at-ceiling to compare classes of different sizes.

**The ground truth is heuristic.** A "wrong" hit may be right. Listen to 5–10 disagreements before believing a surprising number, and don't tune on a P@10 change smaller than 0.05.

**Encode with ONNX, not `laion_clap`.** The stored vectors come from the ONNX encoder (`ClapOnnxModel`). `laion_clap` lives in a different embedding space, and querying across the two is near-random (distances around 1.31, about half the precision). `evaluate.py` uses ONNX by default, and `KALINKA_FORCE_LAION=1` is only for an explicit, flagged comparison.

---

## Human judgments

[`benchmarks/smart-search/relevance-review`](../../../benchmarks/smart-search/relevance-review/README.md) is the manual workflow. It is one standard-library script that a tester runs from a laptop against their own Kalinka: `run` writes a CSV of each query's first 10 results, the tester rates them 2/1/0 or leaves them blank in a spreadsheet, and `report` writes a Markdown report and keeps the ratings in `judgments.json`, keyed by source, query and full track entity ID. On the next release, ratings are reused wherever the same track comes back. New results are flagged, and `report --compare` scores only queries rated in full in both runs. It reports P@K, hit rate, MRR and graded nDCG@K, and shows every partly rated query with its unrated results counted as irrelevant and as clearly relevant, never silently as one or the other.

Use it for everything the metadata can't judge: the `rule: null` queries, a tester's large real-world library, and release-to-release checks. When a tester sends a report, read its coverage before its scores.

## Developing Smart Search

How to work on search quality here:

1. **Name the question first:** model quality (MTG-Jamendo, SDD, model-comparison), this library (the per-library harness), or what people judge relevant (the relevance review). Pick the benchmark before changing code.
2. **Take a baseline before the change**, with the same server settings, K, queries and ground truth. Keep the results files. The run record holds everything needed to repeat the run.
3. **Change one thing:** a ranking knob, the facet filter, the mood blend or query handling, in `packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/searcher/`. Unit tests go with it, as for any other change.
4. **Re-run the same benchmark and compare like with like.** Compare per-query deltas, not just means. Read the negative-lift and failed queries, and listen to some hits. A P@10 change under 0.05 on the heuristic harness is noise. For human ratings, only trust `--compare` on comparable queries.
5. **Report all of it:** the benchmark, the baseline and the result, the coverage, the failures, and what you didn't measure. If the evidence says the model is the limit, say so plainly rather than tuning ranking knobs around it.

**The models are trained elsewhere.** A separate, private training repository holds the training and export pipelines: the V/A mood head and its query-to-mood vocabulary, the distilled audio tower and the INT8 text encoder, and the filename parser (vendored here, see `filename_model/_vendor/README.md`). The base CLAP model is LAION's and stays frozen. This repository only ships the exported artifacts (the `clap-onnx-v*` releases). Don't retrain, fine-tune or replace model weights from here. When a finding calls for a model change, or someone offers training data or help with training, tell them to contact the maintainer by opening an issue.

## Files in this skill

- `SKILL.md`: this file.
- `queries.json`: 100 benchmark queries by category, their metadata rules (null where only a human can judge) and the `artist_labels` map.
- `tools/build_ground_truth.py`: reads the DB into `ground_truth.jsonl`.
- `tools/heuristic_truth.py`: the relevance rules, truth coverage and per-query scoring that both evaluators share.
- `tools/evaluate.py`: encodes queries with ONNX CLAP and scores KNN on both vector indexes.
- `tools/evaluate_endpoint.py`: scores the live `/ai_search` endpoint, recording every query's outcome.
- `tools/analyze.py`: post-hoc lift over random and recall at the ceiling.
- `tests/`: unit tests for the tools above, run by `make test`.
- `mtg_jamendo/`: the library-independent benchmark, see its README.

If a script is out of date with the DB schema or the API, fix the script and its tests together, and keep this file in step.
