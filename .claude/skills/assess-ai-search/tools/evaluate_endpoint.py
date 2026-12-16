#!/usr/bin/env python3
"""Score the live ``/ai_search`` endpoint against the metadata ground truth.

This measures what a listener gets: the server's whole pipeline, asked
through the public API one source and one query at a time. The server
decides how many tracks it returns; the first K are scored here.

A failed query is recorded with its outcome (HTTP error, timeout, server
unreachable, unreadable answer) and left out of the relevance means, so a
network fault never reads as poor relevance. An empty answer is an answer
and scores zero.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import heuristic_truth as truth  # noqa: E402
from heuristic_truth import review  # noqa: E402


def evaluate(client: review.SearchClient, queries_doc: dict, truth_by_id: dict[str, dict],
             source: str, k: int, complete_from: float, log=print) -> dict:
    """Ask every query of ``queries_doc`` once, in order, and score the answers."""
    started = review.utc_now()
    warm_up = client.search("music", source)
    if warm_up.outcome == review.UNREACHABLE:
        raise review.ReviewError(f"Could not reach {client.base}: {warm_up.error}")
    out: dict = {
        "run": {
            "started": started.isoformat(),
            "source": source,
            "k": k,
            "complete_from": complete_from,
            "library_tracks": len(truth_by_id),
            "warm_up": warm_up.outcome,
            "server": client.server_info(source),
        },
        "categories": {},
    }
    for category in queries_doc["categories"]:
        per_query = []
        for query in category["queries"]:
            truth.check_rule(query.get("rule"))
            answer = client.search(query["q"], source)
            entry = {
                "query": query["q"],
                "rule": query.get("rule"),
                "outcome": answer.outcome,
                "error": answer.error,
                "latency_ms": round(answer.latency_ms, 1),
                "n_returned": len(answer.tracks),
                "scored": bool(query.get("rule")) and answer.outcome in review.ANSWERED,
            }
            if entry["scored"]:
                ranked = [review.local_track_id(t.track_id) for t in answer.tracks]
                entry.update(truth.score_query(query["rule"], ranked, truth_by_id, k, complete_from))
            per_query.append(entry)
            log(f"[{category['name']}] {query['q']}: {answer.outcome}, "
                f"{len(answer.tracks)} tracks in {answer.latency_ms:.0f} ms")
        out["categories"][category["name"]] = {
            "per_query": per_query,
            "aggregates": truth.aggregate([e for e in per_query if e["scored"]]),
        }
    everything = [e for c in out["categories"].values() for e in c["per_query"]]
    out["overall"] = summarise(everything)
    out["run"]["finished"] = review.utc_now().isoformat()
    return out


def summarise(entries: list[dict]) -> dict:
    """Relevance over the scored queries, and what became of every query."""
    outcomes: dict[str, int] = {}
    for entry in entries:
        outcomes[entry["outcome"]] = outcomes.get(entry["outcome"], 0) + 1
    answered = [e for e in entries if e["outcome"] in review.ANSWERED]
    latencies = [e["latency_ms"] for e in answered]
    return {
        **truth.aggregate([e for e in entries if e["scored"]]),
        "outcomes": outcomes,
        "unscored_without_rule": sum(1 for e in answered if not e["rule"]),
        "median_latency_ms": statistics.median(latencies) if latencies else None,
        "p90_latency_ms": review.percentile(latencies, 0.9),
        "mean_n_returned": sum(e["n_returned"] for e in answered) / len(answered) if answered else None,
        "unknown_ids": sum(e.get("unknown_ids", 0) for e in entries),
    }


def _number(value) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _ms(value) -> str:
    return "n/a" if value is None else f"{value:.0f} ms"


def main() -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--server", default="http://localhost:8000")
    ap.add_argument("--source", default=review.DEFAULT_SOURCE)
    ap.add_argument("--queries", default=str(here.parent / "queries.json"))
    ap.add_argument("--truth", default="tmp/ai_search_eval/ground_truth.jsonl")
    ap.add_argument("--out", default="tmp/ai_search_eval/results.endpoint.json")
    ap.add_argument("--k", type=int, default=review.DEFAULT_K)
    ap.add_argument("--timeout", type=float, default=review.DEFAULT_TIMEOUT_S)
    ap.add_argument("--complete-from", type=float, default=truth.COMPLETE_FROM,
                    help="truth coverage from which standard recall@K is reported")
    args = ap.parse_args()

    queries_doc = json.loads(Path(args.queries).read_text(encoding="utf-8"))
    truth_by_id = truth.load_truth(Path(args.truth))
    sys.stderr.write(f"Loaded {len(truth_by_id)} ground-truth tracks\n")
    client = review.SearchClient(args.server, args.timeout)
    try:
        out = evaluate(client, queries_doc, truth_by_id, args.source, args.k,
                       args.complete_from, log=lambda line: sys.stderr.write(line + "\n"))
    except review.ReviewError as e:
        sys.stderr.write(f"error: {e}\n")
        return 1

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    ov = out["overall"]
    sys.stderr.write(
        f"Wrote {args.out}\n"
        f"[endpoint] server {out['run']['server']['server_version']}  "
        f"scored={ov['n_queries']}  P@{args.k}={_number(ov.get('mean_p_at_k'))}  "
        f"Hit@{args.k}={_number(ov.get('hit_rate'))}  MRR={_number(ov.get('mrr'))}  "
        f"R-capped@{args.k}={_number(ov.get('mean_capped_recall_at_k'))}  "
        f"R@{args.k}={_number(ov.get('mean_recall_at_k'))} (n={ov.get('n_queries_with_recall', 0)})  "
        f"outcomes={ov['outcomes']}  median_latency={_ms(ov['median_latency_ms'])}\n"
    )
    if ov["unknown_ids"]:
        sys.stderr.write(f"WARNING: {ov['unknown_ids']} returned tracks are not in the ground "
                         "truth: rebuild it from the server's current database\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
