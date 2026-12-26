"""Making the test's music, also when that is interrupted."""

from __future__ import annotations

from pathlib import Path

import pytest

import library


@pytest.fixture
def made(monkeypatch) -> list[str]:
    """Stands in for ffmpeg; the names of what it wrote."""
    names: list[str] = []

    def ffmpeg(*arguments: str) -> None:
        names.append(Path(arguments[-1]).name)
        Path(arguments[-1]).write_bytes(b"music")

    monkeypatch.setattr(library, "_ffmpeg", ffmpeg)
    return names


def _interrupted(*arguments: str) -> None:
    Path(arguments[-1]).write_bytes(b"mu")
    raise KeyboardInterrupt


def _files(root: Path) -> list[str]:
    return sorted(path.name for path in root.rglob("*") if path.is_file())


def test_an_interrupted_track_is_made_again(tmp_path: Path, made: list[str], monkeypatch):
    music, tone = tmp_path / "music", library.tone("Carrier")
    with monkeypatch.context() as interrupted:
        interrupted.setattr(library, "_ffmpeg", _interrupted)
        with pytest.raises(KeyboardInterrupt):
            library._write_tone(music, tone)
    assert _files(tmp_path) == []
    for _ in range(2):
        library._write_tone(music, tone)
    assert made == ["01 Carrier.flac"] and (music / tone.path).read_bytes() == b"music"


def test_an_album_without_its_cue_sheet_is_made_again(tmp_path: Path, made: list[str]):
    library._write_cue_album(tmp_path / "music")
    sheet = tmp_path / "music" / library.CUE_FOLDER / "Single File.cue"
    sheet.unlink()
    library._write_cue_album(tmp_path / "music")
    assert _files(tmp_path) == ["Single File.cue", "Single File.flac"]
    assert 'FILE "Single File.flac" WAVE' in sheet.read_text()
