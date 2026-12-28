"""What is kept between the stages of a run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from report import PASSED, Result, save_results
from stages import Workspace
from subject import BASELINE, RESULTS, UPGRADED


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    """A work folder after every stage."""
    workspace = Workspace(tmp_path)
    image = workspace.image("amd64")
    for folder in (workspace.results(BASELINE).parent, image):
        folder.mkdir(parents=True)
    for stage in RESULTS:
        save_results(workspace.results(stage), [Result("F1", "Title", "test_f1", PASSED, "", 1.0)])
    for file in (workspace.after, workspace.known_faults, image / "a.img", image / "a.img.xz"):
        file.write_text("[]")
    return workspace


def _kept(workspace: Workspace) -> list[str]:
    return [stage for stage in RESULTS if workspace.results(stage).exists()]


def test_a_new_candidate_keeps_only_what_the_old_version_showed(workspace: Workspace):
    workspace.forget_candidate()
    assert _kept(workspace) == [BASELINE] and workspace.known_faults.exists()
    assert not workspace.after.exists() and not list(workspace.image("amd64").glob("*.img*"))


def test_a_board_is_never_given_another_ones_image(workspace: Workspace):
    assert workspace.built_image("amd64").name == "a.img"
    with pytest.raises(SystemExit, match="no rpi234-arm64 image"):
        workspace.built_image("rpi234-arm64")


def test_the_upgraded_database_goes_with_the_upgrades_results(workspace: Workspace):
    workspace.forget(UPGRADED)
    assert not workspace.after.exists() and UPGRADED not in _kept(workspace)
    assert workspace.known_faults.exists()


def test_a_run_of_chosen_checks_never_shrinks_what_is_known(workspace: Workspace):
    workspace.remember_faults(["a: gave up after 30 s", "b: broke"], partial=False)
    workspace.remember_faults(["a: gave up after 31 s", "c: fell over"], partial=True)
    assert json.loads(workspace.known_faults.read_text()) == ["a: gave up after 30 s", "b: broke", "c: fell over"]
    workspace.known_faults.unlink()
    workspace.remember_faults(["c: fell over"], partial=True)
    assert not workspace.known_faults.exists()


def test_without_a_candidate_there_is_a_plain_message(tmp_path: Path):
    with pytest.raises(SystemExit, match="run the build stage first"):
        Workspace(tmp_path).write_report()
