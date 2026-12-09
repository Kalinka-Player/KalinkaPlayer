"""The CLAP model files are fetched once, through the SDK's download, which
never leaves a partial file at the path for the next call to take as the
model."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from kalinka_plugin_localfiles.embedder import clap_onnx

PAYLOAD = b"complete-onnx-bytes"


@pytest.fixture
def downloads(monkeypatch):
    """Stands in for the SDK's download, keeping the addresses asked for; it
    lands PAYLOAD unless ``fails``."""
    calls = SimpleNamespace(asked=[], fails=False)

    def download_file(url, dest, **kwargs):
        calls.asked.append(url)
        if calls.fails:
            return False
        Path(dest).write_bytes(PAYLOAD)
        return True

    monkeypatch.setattr(clap_onnx, "download_file", download_file)
    return calls


def test_a_missing_model_file_is_downloaded(tmp_path, downloads):
    result = clap_onnx._ensure_model_file("clap_tokenizer", str(tmp_path))

    assert result == str(tmp_path / "clap_tokenizer.json")
    assert downloads.asked == [clap_onnx._MODEL_URLS["clap_tokenizer"]]


def test_a_failed_download_gives_no_model_file(tmp_path, downloads):
    downloads.fails = True

    assert clap_onnx._ensure_model_file("clap_tokenizer", str(tmp_path)) is None


def test_existing_dest_short_circuits(tmp_path, downloads):
    """A complete file already on disk skips the download entirely."""
    dest = tmp_path / "clap_tokenizer.json"
    dest.write_bytes(b"already-here")

    result = clap_onnx._ensure_model_file("clap_tokenizer", str(tmp_path))

    assert result == str(dest)
    assert downloads.asked == []


def test_model_dir_is_created_before_use(tmp_path, downloads):
    """Fresh hosts may not have /var/lib/kalinka/models when the
    embedder first runs. The downloader must create the directory
    tree up front so the rest of the function (download, manual
    copy via ckpt_path, etc.) can proceed."""
    nested = tmp_path / "var" / "lib" / "kalinka" / "models"
    assert not nested.exists()

    result = clap_onnx._ensure_model_file("clap_tokenizer", str(nested))

    assert nested.is_dir(), "nested model dir should be created on demand"
    assert result == str(nested / "clap_tokenizer.json")


def test_unknown_model_name_returns_none(tmp_path, downloads):
    result = clap_onnx._ensure_model_file("does_not_exist", str(tmp_path))

    assert result is None
    assert downloads.asked == []


def test_models_download_from_the_project_organisation():
    """GitHub's rename redirect from the old owner ends once a repository is
    created again under that name."""
    for url in clap_onnx._MODEL_URLS.values():
        assert url.startswith(
            "https://github.com/Kalinka-Player/KalinkaPlayer/releases/download/"
        )


def test_distilled_encoder_uses_a_separate_cache_file(tmp_path, downloads):
    legacy = tmp_path / "clap_audio_encoder.onnx"
    legacy.write_bytes(b"v2")
    result = clap_onnx.ClapOnnxModel(str(tmp_path))._encoder_path("clap_audio_encoder")
    assert result == str(tmp_path / "clap_audio_encoder_mn10_v3.onnx")
    assert downloads.asked == [
        "https://github.com/Kalinka-Player/KalinkaPlayer/releases/download/"
        "clap-onnx-v3-pi4/clap_audio_encoder_mn10_v3.onnx"
    ]
    assert legacy.read_bytes() == b"v2"


def test_int8_text_encoder_uses_a_separate_cache_file(tmp_path, downloads):
    legacy = tmp_path / "clap_text_encoder.onnx"
    legacy.write_bytes(b"fp32")
    result = clap_onnx.ClapOnnxModel(str(tmp_path))._encoder_path("clap_text_encoder")
    assert result == str(tmp_path / "clap_text_encoder_int8.onnx")
    assert downloads.asked == [
        "https://github.com/Kalinka-Player/KalinkaPlayer/releases/download/"
        "clap-onnx-v4-pi4/clap_text_encoder_int8.onnx"
    ]
    assert legacy.read_bytes() == b"fp32"


@pytest.mark.parametrize("name", ["clap_audio_encoder", "clap_text_encoder"])
def test_explicit_custom_encoders_survive_upgrade(tmp_path, downloads, name):
    override = tmp_path / "custom"
    override.mkdir()
    model = clap_onnx.ClapOnnxModel(str(tmp_path / "cache"), str(override))
    legacy = override / f"{name}.onnx"
    legacy.write_bytes(b"custom")
    assert model._encoder_path(name) == str(legacy)
    current = override / clap_onnx._MODEL_FILENAMES[name]
    current.write_bytes(b"custom replacement")
    assert model._encoder_path(name) == str(current)
    assert downloads.asked == []
