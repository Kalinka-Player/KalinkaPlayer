"""Telling which tone the sound card played."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sound import RATE, SoundCard, pitch_of


def _tone(pitch: float, seconds: float, level: float = 0.5) -> np.ndarray:
    return level * np.sin(2 * np.pi * pitch * np.arange(int(RATE * seconds)) / RATE)


def _play(path: Path, *parts: np.ndarray) -> None:
    left = (np.concatenate(parts) * 32767).astype("<i2")
    with path.open("ab") as file:
        file.write(np.stack([left, left], axis=1).tobytes())


@pytest.fixture
def card(tmp_path: Path) -> tuple[SoundCard, Path]:
    path = tmp_path / "sound.wav"
    path.write_bytes(bytes(44))
    return SoundCard(path), path


def test_neighbouring_tones_are_told_apart():
    for pitch in (310, 347, 2110):
        assert abs(pitch_of(_tone(pitch, 0.5)) - pitch) <= 3


def test_silence_has_no_pitch():
    assert pitch_of(np.zeros(1000)) == 0.0 and pitch_of(np.zeros(0)) == 0.0


def test_the_pitch_is_that_of_what_played_last(card):
    sound, path = card
    assert sound.played() == 0
    _play(path, _tone(310, 1), _tone(680, 1))
    assert sound.played() == 2 * RATE
    assert abs(sound.latest_pitch() - 680) <= 3


def test_a_tone_from_before_does_not_count(card):
    sound, path = card
    _play(path, _tone(310, 2))
    with pytest.raises(TimeoutError, match="heard nothing"):
        sound.await_pitch(310, timeout=0.5)


def test_silence_after_an_earlier_tone_is_no_sound(card, monkeypatch):
    sound, path = card
    _play(path, _tone(310, 2))
    with pytest.raises(TimeoutError, match="heard nothing"):
        sound.await_sound(timeout=0.5)
    # The card plays on while the wait sleeps.
    monkeypatch.setattr("waiting.time.sleep", lambda _: _play(path, np.zeros(RATE)))
    with pytest.raises(TimeoutError, match=r"heard \[0\]"):
        sound.await_sound(timeout=0.1)
    monkeypatch.setattr("waiting.time.sleep", lambda _: _play(path, _tone(680, 1)))
    sound.await_sound(timeout=5.0)


def test_a_card_that_stops_or_plays_silence_is_silent(card):
    sound, path = card
    _play(path, _tone(310, 1))
    assert sound.falls_silent(within=0.2, for_s=0.05)
