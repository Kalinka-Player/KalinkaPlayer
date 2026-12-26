"""What the report calls a regression."""

from __future__ import annotations

from pathlib import Path

from candidate import Candidate, CandidateRelease
from report import (
    FAILED, PASSED, SKIPPED, Result, has_regressions, load_results, outcome_of, render, save_results, updated,
)
from subject import BASELINE, STAGES, UPGRADED, UPGRADED_PUBLISHED_INSTALLER


def _result(item: str, outcome: str, check: str = "") -> Result:
    return Result(item, f"Title of {item}", check or f"test_{item}", outcome, "why" if outcome != PASSED else "", 1.0)


def _render(tmp_path: Path, by_stage: dict) -> str:
    release = CandidateRelease("bundle", "a/b", "kalinka-v5.28.0", "5.28.0", "5.27.0", ())
    candidate = Candidate(tmp_path, "amd64", {"a/b": "c" * 40}, False, (release,), {"renderer": "0.23.1"})
    return render(candidate, "5.27.0", by_stage)


def test_failing_only_on_the_candidate_is_a_regression(tmp_path: Path):
    by_stage = {BASELINE: [_result("F1", PASSED)], UPGRADED: [_result("F1", FAILED)]}
    assert has_regressions(by_stage)
    assert "1 check(s) failed on the candidate" in _render(tmp_path, by_stage)


def test_failing_before_too_is_none(tmp_path: Path):
    by_stage = {BASELINE: [_result("F1", FAILED)], UPGRADED: [_result("F1", FAILED)]}
    assert not has_regressions(by_stage)
    report = _render(tmp_path, by_stage)
    assert "No regressions" in report and "also fails on the version users have" in report


def test_a_stage_that_did_not_run_is_not_a_pass(tmp_path: Path):
    everything = {stage: [_result("F1", PASSED)] for stage in STAGES}
    assert "Not finished" not in _render(tmp_path, everything)
    report = _render(tmp_path, {BASELINE: everything[BASELINE], UPGRADED: everything[UPGRADED]})
    assert "Not finished" in report and "fresh, restored" in report


def test_without_a_baseline_a_failure_is_not_called_new(tmp_path: Path):
    by_stage = {UPGRADED: [_result("F1", FAILED)]}
    assert has_regressions(by_stage)
    report = _render(tmp_path, by_stage)
    assert "which of them are new is unknown" in report and "did not fail before" not in report


def test_an_item_fails_with_any_of_its_checks():
    assert outcome_of([_result("F1", PASSED, "a"), _result("F1", FAILED, "b")]) == FAILED
    assert outcome_of([_result("F1", PASSED, "a"), _result("F1", SKIPPED, "b")]) == PASSED
    assert outcome_of([]) is None


def test_items_are_in_the_protocols_order(tmp_path: Path):
    report = _render(tmp_path, {UPGRADED: [_result(item, PASSED) for item in ("F10", "F2", "D1")]})
    assert report.index("| D1 |") < report.index("| F2 |") < report.index("| F10 |")


def test_results_are_read_back_as_written(tmp_path: Path):
    results = [_result("F1", FAILED), _result("D2", SKIPPED)]
    save_results(tmp_path / "r.json", results)
    assert load_results(tmp_path / "r.json") == results


def test_what_has_not_changed_is_said_to_be_as_users_have_it(tmp_path: Path):
    assert "| renderer | unchanged | 0.23.1 |" in _render(tmp_path, {})


def test_the_two_installers_are_told_apart(tmp_path: Path):
    by_stage = {UPGRADED: [_result("U3", PASSED)], UPGRADED_PUBLISHED_INSTALLER: [_result("U3", FAILED)]}
    assert has_regressions(by_stage)
    report = _render(tmp_path, by_stage)
    assert "| U3 | Title of U3 | ✅ | ❌ |" in report and "U3 on upgraded-published-installer" in report


def test_checks_run_again_replace_only_themselves():
    earlier = [_result("F1", FAILED), _result("F2", PASSED)]
    again = [_result("F1", PASSED)]
    assert updated(earlier, again) == [earlier[1], again[0]]
    assert updated(earlier, []) == earlier
