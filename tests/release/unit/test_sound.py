"""Telling which tone the sound card played."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest

from sound import RATE, LoopbackRecorder, SoundCard, pitch_of
from waiting import wait_until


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


class _Box:
    """A box whose recording is what a local command prints."""

    def __init__(self, recording: str) -> None:
        self._recording = recording

    def run(self, command: str) -> str:
        return ""

    def spawn(self, command: str, output) -> subprocess.Popen:
        return subprocess.Popen(["sh", "-c", self._recording], stdout=output, start_new_session=True)


def test_a_recording_is_heard_like_a_sound_card(tmp_path: Path):
    left = (_tone(680, 1) * (2**31 - 1)).astype("<i4")
    (tmp_path / "tone").write_bytes(np.stack([left, left], axis=1).tobytes())
    recorder = LoopbackRecorder(_Box(f"cat {tmp_path / 'tone'}; exec sleep 60"), tmp_path / "board" / "sound.raw")
    recorder.start()
    try:
        sound = recorder.card
        wait_until(lambda: sound.played() == RATE, timeout=5, interval=0.05, what="the whole tone")
        assert abs(sound.latest_pitch() - 680) <= 3
        assert float(abs(sound.samples(0, RATE)).max()) == pytest.approx(0.5, abs=1e-3)
    finally:
        recorder.stop()


@pytest.fixture
def recorder(tmp_path: Path):
    """One that has recorded a moment of silence and gets no more for now."""
    recorder = LoopbackRecorder(_Box("head -c 8000 /dev/zero; exec sleep 60"), tmp_path / "sound.raw")
    recorder.start()
    yield recorder
    recorder.stop()


def test_a_recording_that_stands_still_is_not_taken_for_silence(recorder: LoopbackRecorder, tmp_path: Path):
    wait_until(lambda: recorder.card.played() == 1000, timeout=5, interval=0.05, what="all of it")
    assert not recorder.card.falls_silent(within=0.2, for_s=0.05)

    def play_silence(_: float) -> None:
        with (tmp_path / "sound.raw").open("ab") as file:
            file.write(bytes(8000))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("sound.time.sleep", play_silence)
        assert recorder.card.falls_silent(within=0.2)


def test_a_recording_that_died_is_not_taken_for_silence(recorder: LoopbackRecorder):
    recorder._recording.kill()
    recorder._recording.wait()
    with pytest.raises(RuntimeError, match="recording of the loopback sound device ended"):
        recorder.card.falls_silent(within=0.2, for_s=0.05)
    recorder.stop()
    with pytest.raises(RuntimeError, match="nothing records"):
        recorder.card.played()


def test_a_recording_that_ends_is_said_so(tmp_path: Path):
    with pytest.raises(RuntimeError, match="ended with 3"):
        LoopbackRecorder(_Box("exit 3"), tmp_path / "sound.raw").start()
