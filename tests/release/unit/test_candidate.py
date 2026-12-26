"""How a candidate's packages are named and built."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from candidate import Asset, Builder, half_of, package_and_version, require_version
from trains import BUNDLE, NextRelease, git


@pytest.mark.parametrize(("cpus", "half"), [(range(22), "0,1,2,3,4,5,6,7,8,9,10"), ({7, 3, 5}, "3"), ({4}, "4")])
def test_a_build_takes_half_of_the_cpus(cpus, half: str):
    assert half_of(cpus) == half


def test_a_debs_package_and_version_are_read_from_either_naming():
    assert package_and_version("kalinka-server_5.28.0_all.deb") == ("kalinka-server", "5.28.0")
    assert package_and_version("kalinka-renderer-0.24.0.debian-13.amd64.deb") == ("kalinka-renderer", "0.24.0")
    with pytest.raises(ValueError):
        package_and_version("notes.txt")


def test_a_build_under_another_version_is_refused():
    release = NextRelease(BUNDLE, "5.28.0", "5.27.0")
    sdk = Asset("kalinka-plugin-sdk_3.30.0_all.deb", 1, "")
    require_version(release, [sdk, Asset("kalinka-server_5.28.0_all.deb", 1, "")])
    with pytest.raises(RuntimeError, match="kalinka-server 5.27.0"):
        require_version(release, [sdk, Asset("kalinka-server_5.27.0_all.deb", 1, "")])
    with pytest.raises(RuntimeError, match="not at all"):
        require_version(release, [sdk])


def test_a_released_commit_can_be_built_under_another_version(tmp_path: Path):
    checkout = tmp_path / "checkout"
    for command in (["init", str(checkout)], ["-C", str(checkout), "commit", "--allow-empty", "-m", "x"],
                    ["-C", str(checkout), "tag", "kalinka-v5.27.0"], ["-C", str(checkout), "tag", "kalinka-renderer-v1.0.0"]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *command], check=True,
                       capture_output=True)
    clone = Builder(tmp_path / "work", "amd64", None)._clone(checkout, "HEAD", NextRelease(BUNDLE, "5.28.0", "5.27.0"))
    assert git(clone, "describe", "--tags", "--match", "kalinka-v*") == "kalinka-v5.28.0"
    assert git(clone, "tag", "--list", "kalinka-renderer-v*")
    assert git(checkout, "tag", "--list", "kalinka-v*") == "kalinka-v5.27.0"
