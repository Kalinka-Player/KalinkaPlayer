"""One page saying what was tested and how each item of the protocol went, on
the version users have and on the candidate."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Optional

from candidate import Candidate
from subject import BASELINE, RESULTS, STAGES

PASSED, FAILED, SKIPPED = "passed", "failed", "skipped"
_MARKS = {PASSED: "✅", FAILED: "❌", SKIPPED: "➖"}
_WORST_FIRST = (FAILED, PASSED, SKIPPED)


@dataclass(frozen=True)
class Result:
    item: str
    title: str
    check: str
    outcome: str
    detail: str
    seconds: float


def save_results(path: Path, results: Iterable[Result]) -> None:
    path.write_text(json.dumps([asdict(result) for result in results], indent=2, ensure_ascii=False) + "\n")


def load_results(path: Path) -> list[Result]:
    return [Result(**entry) for entry in json.loads(path.read_text())]


def updated(earlier: Iterable[Result], latest: list[Result]) -> list[Result]:
    """``earlier``, with every check that ran again as ``latest`` has it."""
    again = {result.check for result in latest}
    return [result for result in earlier if result.check not in again] + latest


def outcome_of(results: Iterable[Result]) -> Optional[str]:
    """How an item went over all of its checks; None when none ran."""
    outcomes = {result.outcome for result in results}
    return next((outcome for outcome in _WORST_FIRST if outcome in outcomes), None)


def regressions(by_stage: dict[str, list[Result]]) -> list[tuple[str, Result]]:
    """What failed on the candidate without having failed on the version users have."""
    already = {result.check for result in by_stage.get(BASELINE, []) if result.outcome == FAILED}
    return [(stage, result) for stage, results in by_stage.items() if stage != BASELINE
            for result in results if result.outcome == FAILED and result.check not in already]


def _order(item: str) -> tuple[str, int]:
    return item[0], int(item[1:])


def _verdict(by_stage: dict[str, list[Result]]) -> list[str]:
    missing = [stage for stage in STAGES if not by_stage.get(stage)]
    new = regressions(by_stage)
    any_failed = any(result.outcome == FAILED for results in by_stage.values() for result in results)
    lines = []
    if new and BASELINE in missing:
        lines.append(f"**{len(new)} check(s) failed on the candidate.** The version users have was not checked,"
                     " so which of them are new is unknown.")
    elif new:
        lines.append(f"**{len(new)} check(s) failed on the candidate that did not fail before.**")
    elif any_failed:
        lines.append("**No regressions in what was run.** What failed also fails on the version users have.")
    else:
        lines.append("**Every check that ran passed.**")
    if missing:
        lines.append(f"**Not finished:** nothing was checked on {', '.join(missing)}.")
    lines.append("The manual items in PROTOCOL.md still need a person before sign-off.")
    return lines


def render(candidate: Candidate, baseline: Optional[str], by_stage: dict[str, list[Result]]) -> str:
    """The report. ``baseline`` is the version upgraded from, None before that box has started once."""
    stages = [stage for stage in RESULTS if stage in by_stage]
    titles = {result.item: result.title for results in by_stage.values() for result in results}
    lines = ["# Release system test", ""]
    if baseline is not None:
        lines += [f"Upgraded from the published image with {baseline}.", ""]
    lines += ["| Component | Candidate | Users have |", "|---|---|---|"]
    lines += [f"| {r.train} | {r.version} | {r.published or 'nothing yet'} |" for r in candidate.releases]
    lines += [f"| {train} | unchanged | {version} |" for train, version in candidate.unchanged.items()]
    lines += ["", *(f"- `{repo}` at `{commit}`" for repo, commit in candidate.commits.items())]
    if not candidate.acoustid_key:
        lines.append("- Built without the AcoustID application key, so account linking was not tested.")

    failed = {stage: [r for r in by_stage[stage] if r.outcome == FAILED] for stage in stages}
    already = {r.check for r in failed.get(BASELINE, [])}
    lines += ["", "## Verdict", "", *_verdict(by_stage)]

    lines += ["", "## Items", "", "| Item | What | " + " | ".join(stages) + " |", "|---|---|" + "---|" * len(stages)]
    for item in sorted(titles, key=_order):
        cells = []
        for stage in stages:
            outcome = outcome_of(r for r in by_stage[stage] if r.item == item)
            cells.append(_MARKS[outcome] if outcome else "")
        lines.append(f"| {item} | {titles[item]} | " + " | ".join(cells) + " |")
    lines += ["", "✅ passed · ❌ failed · ➖ not checked on this box · blank: not part of that stage"]

    for stage in stages:
        for result in failed[stage]:
            known = " (also fails on the version users have)" if stage != BASELINE and result.check in already else ""
            lines += ["", f"### ❌ {result.item} on {stage}: {result.title}{known}", "", f"`{result.check}`", "",
                      "```text", result.detail.strip()[-4000:], "```"]
    skipped = [(stage, r) for stage in stages for r in by_stage[stage] if r.outcome == SKIPPED]
    if skipped:
        lines += ["", "## Not checked", ""]
        lines += [f"- {r.item} on {stage}, `{r.check}`: {r.detail}" for stage, r in skipped]
    return "\n".join(lines) + "\n"


def has_regressions(by_stage: dict[str, list[Result]]) -> bool:
    return bool(regressions(by_stage))
