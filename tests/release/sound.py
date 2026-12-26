"""What the streamer played: from the file QEMU writes its sound card's output
to, or recorded over SSH from a Raspberry Pi's loopback sound device."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import IO, Callable, Optional, Protocol

import numpy as np

from waiting import wait_until

RATE = 44100
_CHANNELS = 2
_WAV_HEADER_BYTES = 44
#: The end of ALSA's loopback card that a player is given; what goes in comes out of its other device.
LOOPBACK = "hw:CARD=Loopback,DEV=0"
_RECORD = f"arecord -q -D hw:CARD=Loopback,DEV=1,SUBDEV=0 -f S32_LE -r {RATE} -c {_CHANNELS} -t raw"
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
    """The card's output so far, a file that grows at least while something plays.

    @param sample How one sample of one channel is stored.
    @param header How many bytes come before the first.
    """

    #: Whether the file may stop growing when nothing plays.
    _rests = True

    def __init__(self, path: Path, *, sample: str = "<i2", header: int = _WAV_HEADER_BYTES) -> None:
        self._path = path
        self._sample = np.dtype(sample)
        self._header = header
        self._frame_bytes = self._sample.itemsize * _CHANNELS

    def played(self) -> int:
        """How many frames have come out of the card since it was switched on."""
        try:
            return max(0, self._path.stat().st_size - self._header) // self._frame_bytes
        except OSError:
            return 0

    def samples(self, start: int, count: int) -> np.ndarray:
        """The left channel of ``count`` frames from ``start``, within ±1."""
        with self._path.open("rb") as file:
            file.seek(self._header + start * self._frame_bytes)
            data = file.read(count * self._frame_bytes)
        frames = np.frombuffer(data[: len(data) // self._frame_bytes * self._frame_bytes], dtype=self._sample)
        return frames.reshape(-1, _CHANNELS)[:, 0] / -float(np.iinfo(self._sample).min)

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
            if (grown or self._rests) and pitch_of(self.samples(before, grown)) == 0.0:
                return True
        return False


class Recording(SoundCard):
    """What a box plays, silence included, for as long as something records it.

    @param assert_going_on Raises when nothing does any more.
    """

    _rests = False

    def __init__(self, path: Path, assert_going_on: Callable[[], None]) -> None:
        super().__init__(path, sample="<i4", header=0)
        self._assert_going_on = assert_going_on

    def played(self) -> int:
        self._assert_going_on()
        return super().played()


class Remote(Protocol):
    """The box a :class:`LoopbackRecorder` records."""

    def run(self, command: str) -> str: ...

    def spawn(self, command: str, output: IO[bytes]) -> subprocess.Popen: ...


class LoopbackRecorder:
    """Records what a box plays into :data:`LOOPBACK`. That output takes only
    the rate it is recorded at, like a DAC that knows one."""

    def __init__(self, box: Remote, file: Path) -> None:
        self._box = box
        self._file = file
        self._recording: Optional[subprocess.Popen] = None
        self.card = Recording(file, self._assert_going_on)

    def start(self) -> None:
        """Give the box the sound device, now and after a restart, and record it until :meth:`stop`."""
        self.stop()
        # A recording whose connection was lost can go on, and would keep the device from this one.
        self._box.run("while pkill -x arecord; do sleep 0.2; done;"
                      " echo snd-aloop > /etc/modules-load.d/release-test.conf; modprobe snd-aloop")
        self._file.parent.mkdir(parents=True, exist_ok=True)
        with self._file.open("wb") as output:
            self._recording = self._box.spawn(_RECORD, output)
        wait_until(lambda: self.card.played() > 0, timeout=30, interval=0.25,
                   what="the loopback sound device to be recorded")

    def _assert_going_on(self) -> None:
        if self._recording is None:
            raise RuntimeError("nothing records the loopback sound device")
        if self._recording.poll() is not None:
            raise RuntimeError(f"the recording of the loopback sound device ended with {self._recording.returncode}")

    def stop(self) -> None:
        if self._recording is not None and self._recording.poll() is None:
            os.killpg(self._recording.pid, signal.SIGTERM)
            self._recording.wait()
        self._recording = None
