"""Running the checks of a stage."""

from __future__ import annotations

from pathlib import Path

import pytest

from checking import run_checks
from report import PASSED, Result, load_results, save_results
from subject import RESTORED, Subject


def test_choosing_checks_this_box_has_none_of_keeps_its_results(tmp_path: Path):
    subject = Subject(RESTORED, None, None, None, None, "5.28.0", "cursor")
    earlier = [Result("F1", "Title", "test_f1", PASSED, "", 1.0)]
    save_results(tmp_path / "restored.json", earlier)
    run_checks(subject, tmp_path / "restored.json", "no_check_is_called_this")
    assert load_results(tmp_path / "restored.json") == earlier


def test_checks_that_cannot_run_are_no_result(tmp_path: Path):
    subject = Subject(RESTORED, None, None, None, None, "5.28.0", "cursor")
    with pytest.raises(RuntimeError, match="did not run"):
        run_checks(subject, tmp_path / "restored.json", "not a valid ( expression")
    assert not (tmp_path / "restored.json").exists()
