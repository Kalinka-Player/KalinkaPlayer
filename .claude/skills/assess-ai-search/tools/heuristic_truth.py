"""Metadata-derived relevance for the per-library benchmark.

A track is relevant to a query when its metadata fits the query's rule in
``queries.json``: the album's genre tag, the curated artist labels, the
artist's name, the release year. Nothing a model predicted takes part: the
searcher's own predictions cannot be independent evidence of its quality, so
a query with no metadata rule (``"rule": null``) is left to human judgment.

The scoring itself lives in the relevance-review tool, so the heuristic and
the human numbers are computed by the same code.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Iterable, Optional

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "benchmarks" / "smart-search" / "relevance-review"))

import smart_search_review as review  # noqa: E402

RULE_FIELDS = (
    "album_genre_contains", "artist_label_in", "artist_in", "year_min", "year_max", "_combine",
)
#: A query whose relevant set the metadata decides for at least this share of
#: the library is complete enough for standard recall@K.
COMPLETE_FROM = 0.9


def load_truth(path: Path) -> dict[str, dict]:
    truth: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            truth[record["track_id"]] = record
    return truth


def check_rule(rule: Optional[dict]) -> None:
    """Refuse a rule naming a field this harness no longer reads, such as the
    retired ``tags_predicted`` ones, rather than score it as never matching."""
    unknown = set(rule or {}) - set(RULE_FIELDS)
    if unknown:
        raise ValueError(f"rule fields no longer supported: {', '.join(sorted(unknown))}")


def is_relevant(track: dict, rule: dict) -> bool:
    """Whether the track fits the rule. Its checks are OR-ed unless
    ``_combine`` is ``AND``; ``year_min`` and ``year_max`` are one check."""
    checks: list[bool] = []
    if "album_genre_contains" in rule:
        genre = (track.get("album_genre") or "").lower()
        checks.append(any(w.lower() in genre for w in rule["album_genre_contains"]))
    if "artist_label_in" in rule:
        wanted = {w.lower() for w in rule["artist_label_in"]}
        checks.append(bool(wanted & {label.lower() for label in track.get("artist_labels") or []}))
    if "artist_in" in rule:
        wanted = {w.lower() for w in rule["artist_in"]}
        checks.append((track.get("artist") or "").lower() in wanted)
    if "year_min" in rule or "year_max" in rule:
        year = track.get("year")
        checks.append(
            year is not None
            and year >= rule.get("year_min", year)
            and year <= rule.get("year_max", year)
        )
    if not checks:
        return False
    return all(checks) if _all_of(rule) else any(checks)


def _all_of(rule: dict) -> bool:
    return rule.get("_combine", "OR").upper() == "AND"


def _decidable(track: dict, rule: dict) -> bool:
    """Whether the track's metadata is there for every part of the rule that
    can rule it out. Curated labels only add tracks to an OR rule, but limit
    an AND rule, or one made of labels alone, to the curated artists."""
    labels_only = not set(rule) - {"artist_label_in", "_combine"}
    if (labels_only or (_all_of(rule) and "artist_label_in" in rule)) and not track.get("artist_labels"):
        return False
    if "album_genre_contains" in rule and not track.get("album_genre"):
        return False
    if ("year_min" in rule or "year_max" in rule) and track.get("year") is None:
        return False
    if "artist_in" in rule and not track.get("artist"):
        return False
    return True


def truth_coverage(rule: dict, tracks: Iterable[dict]) -> float:
    """The share of the library whose metadata lets the rule decide."""
    tracks = list(tracks)
    if not tracks:
        return 0.0
    return sum(1 for t in tracks if _decidable(t, rule)) / len(tracks)


def score_query(
    rule: dict,
    ranked_ids: list[str],
    truth_by_id: dict[str, dict],
    k: int,
    complete_from: float = COMPLETE_FROM,
) -> dict:
    """One ranking's heuristic scores.

    ``capped_recall_at_k`` is relevant hits over ``min(K, relevant)``, the
    share of what K results could have found. ``recall_at_k`` is standard
    recall over every relevant track, and is given only when the rule
    decides at least ``complete_from`` of the library; otherwise None.
    """
    tracks = truth_by_id.values()
    total_relevant = sum(1 for t in tracks if is_relevant(t, rule))
    coverage = truth_coverage(rule, tracks)
    flags = [bool(truth_by_id.get(tid) and is_relevant(truth_by_id[tid], rule))
             for tid in ranked_ids[:k]]
    scores = review.score_ranking([int(f) for f in flags], [1] * total_relevant, k)
    found = sum(flags)
    complete = total_relevant > 0 and coverage >= complete_from
    return {
        "total_relevant": total_relevant,
        "truth_coverage": round(coverage, 4),
        "unknown_ids": sum(1 for tid in ranked_ids[:k] if tid not in truth_by_id),
        "topk": [
            {"rank": rank, "track_id": tid, "relevant": flag, "label": _label(truth_by_id.get(tid))}
            for rank, (tid, flag) in enumerate(zip(ranked_ids[:k], flags), start=1)
        ],
        "precision_at_k": scores.precision,
        "hit": bool(scores.hit),
        "reciprocal_rank": scores.reciprocal_rank,
        "capped_recall_at_k": found / min(k, total_relevant) if total_relevant else 0.0,
        "recall_at_k": found / total_relevant if complete else None,
    }


def _label(track: Optional[dict]) -> str:
    if not track:
        return "<not in ground truth>"
    return f"{track.get('artist') or '?'} — {track.get('title') or '?'}"


def aggregate(per_query: list[dict]) -> dict:
    """Means over the scored queries. Standard recall is averaged over the
    queries that have it, and their number is given beside it."""
    n = len(per_query)
    if n == 0:
        return {"n_queries": 0}
    with_recall = [r["recall_at_k"] for r in per_query if r["recall_at_k"] is not None]
    return {
        "n_queries": n,
        "mean_p_at_k": sum(r["precision_at_k"] for r in per_query) / n,
        "hit_rate": sum(1 for r in per_query if r["hit"]) / n,
        "mrr": sum(r["reciprocal_rank"] for r in per_query) / n,
        "mean_capped_recall_at_k": sum(r["capped_recall_at_k"] for r in per_query) / n,
        "mean_recall_at_k": sum(with_recall) / len(with_recall) if with_recall else None,
        "n_queries_with_recall": len(with_recall),
    }
