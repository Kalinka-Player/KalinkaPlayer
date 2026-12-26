"""Downloading what is published, also when that is interrupted."""

from __future__ import annotations

import hashlib
import lzma
import os
from pathlib import Path

import pytest

from published import published_image

_NAME = "kalinka-5.27.0-amd64.img"


@pytest.fixture
def release(tmp_path: Path, monkeypatch) -> Path:
    """A release's files, which a stand-in for gh downloads."""
    assets, tools = tmp_path / "assets", tmp_path / "bin"
    for folder in (assets, tools):
        folder.mkdir()
    gh = tools / "gh"
    gh.write_text(f'#!/bin/sh\nwhile [ "$1" != --dir ]; do shift; done\ncp {assets}/* "$2"\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    archive = lzma.compress(b"image" * 1000)
    (assets / f"{_NAME}.xz").write_bytes(archive)
    (assets / "SHA256SUMS").write_text(f"{hashlib.sha256(archive).hexdigest()}  {_NAME}.xz\n")
    return assets / f"{_NAME}.xz"


def test_a_broken_download_is_not_kept(tmp_path: Path, release: Path):
    whole = release.read_bytes()
    release.write_bytes(whole[:-10])
    with pytest.raises(Exception, match="sha256sum"):
        published_image("v1", tmp_path / "cache")
    release.write_bytes(whole)
    image = published_image("v1", tmp_path / "cache")
    assert image.read_bytes() == b"image" * 1000
    assert [file.name for file in image.parent.iterdir()] == [_NAME]


def test_an_image_is_downloaded_once(tmp_path: Path, release: Path):
    image = published_image("v1", tmp_path / "cache")
    release.unlink()
    assert published_image("v1", tmp_path / "cache") == image
