"""Which releases a commit calls for, and under which versions."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from trains import BUNDLE, PLAYER_REPO, RENDERER, SUPERVISOR, TRANSCODER, next_release, plan, unchanged, version_key


def _git(checkout: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                   check=True, capture_output=True)


def _commit(checkout: Path, *paths: str) -> None:
    for path in paths:
        file = checkout / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(file.read_text() + "x" if file.exists() else "x")
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-m", "change")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A repository where every train but the transcoder has been released."""
    _git(tmp_path, "init", "-b", "main")
    _commit(tmp_path, "packages/kalinka-server/a.py", "packages/kalinka-renderer/a.cpp",
            "packages/kalinka-supervisor/a.go", "packages/kalinka-transcoder/a.cpp")
    for tag in ("kalinka-v5.9.0", "kalinka-v5.27.1", "kalinka-renderer-v0.23.1", "kalinka-supervisor-v0.12.0",
                "kalinka-v5.28.0-rc1"):
        _git(tmp_path, "tag", tag)
    return tmp_path


def test_only_what_changed_is_released(checkout: Path):
    _commit(checkout, "packages/kalinka-server/a.py")
    assert next_release(BUNDLE, checkout, "HEAD").version == "5.28.0"
    assert next_release(RENDERER, checkout, "HEAD") is None


def test_tests_and_documents_call_for_no_release(checkout: Path):
    _commit(checkout, "packages/kalinka-server/tests/test_a.py", "packages/kalinka-server/README.md")
    assert next_release(BUNDLE, checkout, "HEAD") is None


@pytest.mark.parametrize("path", ("constraints.txt", "scripts/install-supervisor.sh"))
def test_what_the_server_carries_from_elsewhere_counts(checkout: Path, path: str):
    _commit(checkout, path)
    assert next_release(BUNDLE, checkout, "HEAD").version == "5.28.0"


def test_what_is_not_planned_stays_as_users_have_it(checkout: Path):
    _commit(checkout, "packages/kalinka-server/a.py")
    checkouts = {PLAYER_REPO: (checkout, "HEAD")}
    planned = plan(checkouts, {}, frozenset({"supervisor", "transcoder"}))
    assert unchanged(checkouts, planned) == {"renderer": "0.23.1", "supervisor": "0.12.0"}


def test_a_train_never_released_starts_at_its_first_version(checkout: Path):
    release = next_release(TRANSCODER, checkout, "HEAD")
    assert (release.version, release.published) == ("0.1.0", None)


def test_a_chosen_version_is_released_whether_or_not_it_changed(checkout: Path):
    assert next_release(SUPERVISOR, checkout, "HEAD", "1.0.0").tag == "kalinka-supervisor-v1.0.0"
    with pytest.raises(ValueError):
        next_release(SUPERVISOR, checkout, "HEAD", "1.0")


def test_a_repository_without_a_checkout_keeps_its_release(checkout: Path):
    _commit(checkout, "packages/kalinka-server/a.py")
    planned = plan({PLAYER_REPO: (checkout, "HEAD")}, {}, frozenset({"transcoder"}))
    assert [release.train.name for release in planned] == ["bundle"]


def test_versions_order_by_number():
    assert version_key("5.9.0") < version_key("5.28.0")
