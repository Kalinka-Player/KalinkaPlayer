"""What libsndfile cannot decode, when it is what decodes a track."""

import io
import sys
import types

import numpy as np
import pytest
from kalinka_plugin_localfiles.embedder.clap_onnx import ClapOnnxModel

sf = pytest.importorskip("soundfile")

TRACK = "smb://nas/music/damaged.flac"


@pytest.fixture
def clap(tmp_path):
    model = ClapOnnxModel(str(tmp_path))
    model._audio_session = object()
    return model


def test_a_damaged_track_is_named_in_the_log(clap, caplog, monkeypatch):
    # Imported before the seek that fails, and not always installed.
    monkeypatch.setitem(sys.modules, "soxr", types.ModuleType("soxr"))
    noise = np.random.default_rng(1).uniform(-0.5, 0.5, 8000 * 40)
    flac = io.BytesIO()
    sf.write(flac, noise, 8000, format="FLAC")
    audio = bytearray(flac.getvalue())
    audio[len(audio) // 10 :] = bytes(len(audio) - len(audio) // 10)

    assert clap.get_audio_embedding(io.BytesIO(audio), TRACK) is None

    assert [r.getMessage() for r in caplog.records] == [
        f"libsndfile cannot decode {TRACK} at 10 s; skipping it"
    ]


def test_what_is_no_audio_is_named_in_the_log(clap, caplog):
    assert clap.get_audio_embedding(io.BytesIO(b"not audio"), TRACK) is None
    assert f"Failed to open {TRACK}: " in caplog.text
