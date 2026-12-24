"""The notes every kalinka-renderer-v* release is published with.

They used to promise a Flatpak for every architecture whenever any bundle
built, so the release whose x86_64 build failed still sent amd64 users to
``kalinka-renderer-<arch>.flatpak``. The notes now name the bundles the
release directory holds, and say which architecture has none.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
NOTES = REPO / "scripts" / "renderer-release-notes.sh"
TAG = "kalinka-renderer-v1.2.3"
BUNDLES = ("kalinka-renderer-x86_64.flatpak", "kalinka-renderer-aarch64.flatpak")
README_LINK = re.compile(
    r"https://github\.com/Kalinka-Player/KalinkaPlayer/blob/main/([\w./-]+\.md)"
)


def _run(*args: str, repository: str | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_REPOSITORY"}
    if repository:
        env["GITHUB_REPOSITORY"] = repository
    return subprocess.run(
        ["bash", str(NOTES), *args], capture_output=True, text=True, env=env
    )


def _notes(release: Path) -> subprocess.CompletedProcess:
    return _run(TAG, str(release))


def _release(tmp_path: Path, *names: str, empty: tuple[str, ...] = ()) -> Path:
    release = tmp_path / "release"
    release.mkdir()
    for name in (
        "kalinka-renderer-1.2.3.debian-13.arm64.deb",
        "kalinka-renderer-1.2.3-1.fc44.x86_64.rpm",
        *names,
    ):
        (release / name).write_bytes(b"package")
    for name in empty:
        (release / name).touch()
    return release


def _flatpak_line(notes: str) -> str:
    return next(line for line in notes.splitlines() if "**Flatpak" in line)


@pytest.mark.parametrize(
    "present, missing",
    [
        (BUNDLES, None),
        (("kalinka-renderer-aarch64.flatpak",), "x86_64"),
        (("kalinka-renderer-x86_64.flatpak",), "aarch64"),
    ],
)
def test_the_notes_name_only_the_bundles_the_release_holds(tmp_path, present, missing):
    result = _notes(_release(tmp_path, *present))
    assert result.returncode == 0, result.stderr
    line = _flatpak_line(result.stdout)
    for bundle in BUNDLES:
        assert (f"`{bundle}`" in line) == (bundle in present)
    if missing:
        assert f"and no bundle for {missing}." in line
    else:
        assert "no bundle" not in line
    assert "`flatpak install --user ./kalinka-renderer-$(uname -m).flatpak`" in line


def test_an_empty_bundle_is_not_a_bundle(tmp_path):
    release = _release(
        tmp_path,
        "kalinka-renderer-aarch64.flatpak",
        empty=("kalinka-renderer-x86_64.flatpak",),
    )
    line = _flatpak_line(_notes(release).stdout)
    assert "`kalinka-renderer-x86_64.flatpak`" not in line
    assert "and no bundle for x86_64." in line


def test_a_release_without_bundles_says_so(tmp_path):
    notes = _notes(_release(tmp_path)).stdout
    assert _flatpak_line(notes) == (
        "**Flatpak:** this release has no bundle for x86_64 or aarch64."
    )
    assert ".flatpak" not in notes
    assert "flatpak install" not in notes


def test_the_notes_install_the_tagged_version(tmp_path):
    notes = _notes(_release(tmp_path, *BUNDLES)).stdout
    assert (
        f"curl -fsSL https://raw.githubusercontent.com/Kalinka-Player/KalinkaPlayer/{TAG}/"
        "scripts/install-renderer.sh | sudo bash -s -- 1.2.3"
    ) in notes.splitlines()
    assert "`kalinka-renderer-1.2.3.debian-13.arm64.deb`" in notes
    assert re.search(r"^Verify downloads with `sha256sum -c SHA256SUMS", notes, re.M)
    assert re.search(r"^## Install$", notes, re.M)


def test_the_readme_the_notes_link_is_in_the_repository(tmp_path):
    notes = _notes(_release(tmp_path, *BUNDLES)).stdout
    linked = README_LINK.findall(notes)
    assert linked == ["packages/kalinka-renderer/flatpak/README.md"]
    assert all((REPO / doc).is_file() for doc in linked)


def test_the_notes_link_the_repository_the_workflow_runs_in(tmp_path):
    release = _release(tmp_path, *BUNDLES)
    notes = _run(TAG, str(release), repository="someone/fork").stdout
    assert (
        f"https://raw.githubusercontent.com/someone/fork/{TAG}/scripts/install-renderer.sh"
    ) in notes
    assert "github.com/someone/fork/blob/main/" in notes
    assert "Kalinka-Player/KalinkaPlayer" not in notes


@pytest.mark.parametrize(
    "args",
    [
        ("kalinka-v1.2.3", "."),
        ("kalinka-renderer-v", "."),
        (TAG,),
        (TAG, "/nonexistent"),
    ],
)
def test_a_wrong_tag_or_directory_is_refused(args):
    result = _run(*args)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "usage:" in result.stderr
