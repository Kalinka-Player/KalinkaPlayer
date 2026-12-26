"""What the streamer's sound card played, from the file QEMU writes it to."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

import numpy as np

from waiting import wait_until

RATE = 44100
_FRAME_BYTES = 4
_WAV_HEADER_BYTES = 44
#: Quieter than this is silence: a 16-bit card's own rounding is some 90 dB down.
_SILENCE = 1e-3
_WINDOW_S = 0.5


def pitch_of(samples: np.ndarray, rate: int = RATE) -> float:
    """The strongest frequency in ``samples``, or 0 for silence."""
    if len(samples) == 0 or np.abs(samples).max() < _SILENCE:
        return 0.0
    spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
    return float(np.argmax(spectrum) * rate / len(samples))


class SoundCard:
    """The card's output so far. It only grows while something plays."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def played(self) -> int:
        """How many frames have come out of the card since it was switched on."""
        try:
            return max(0, self._path.stat().st_size - _WAV_HEADER_BYTES) // _FRAME_BYTES
        except OSError:
            return 0

    def samples(self, start: int, count: int) -> np.ndarray:
        """The left channel of ``count`` frames from ``start``, within ±1."""
        with self._path.open("rb") as file:
            file.seek(_WAV_HEADER_BYTES + start * _FRAME_BYTES)
            data = file.read(count * _FRAME_BYTES)
        frames = np.frombuffer(data[: len(data) // _FRAME_BYTES * _FRAME_BYTES], dtype="<i2")
        return frames.reshape(-1, 2)[:, 0] / 32768

    def latest_pitch(self) -> float:
        """The pitch of the last half second played."""
        window = int(RATE * _WINDOW_S)
        return pitch_of(self.samples(max(0, self.played() - window), window))

    def await_pitch(self, expected: float, *, timeout: float = 20.0) -> None:
        """Wait until the card plays a tone of ``expected`` Hz, now and not earlier."""
        self._await_playing(lambda pitch: abs(pitch - expected) <= 3, f"a {expected:.0f} Hz tone", timeout)

    def await_sound(self, *, timeout: float = 20.0) -> None:
        """Wait until the card plays anything but silence, now and not earlier."""
        self._await_playing(lambda pitch: pitch > 0, "a sound", timeout)

    def _await_playing(self, wanted: Callable[[float], bool], what: str, timeout: float) -> None:
        start = self.played()
        heard: list[int] = []

        def plays() -> bool:
            if self.played() - start < RATE * _WINDOW_S:
                return False
            pitch = self.latest_pitch()
            if not heard or heard[-1] != round(pitch):
                heard.append(round(pitch))
            return wanted(pitch)

        wait_until(plays, timeout=timeout, interval=0.25, what=f"{what} from the sound card",
                   progress=lambda: f"heard {heard or 'nothing'} Hz")

    def falls_silent(self, *, within: float = 5.0, for_s: float = 1.5) -> bool:
        """Whether the card soon stops, or plays only silence, for a while."""
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            before = self.played()
            time.sleep(for_s)
            grown = self.played() - before
            if grown == 0 or pitch_of(self.samples(before, grown)) == 0.0:
                return True
        return False
