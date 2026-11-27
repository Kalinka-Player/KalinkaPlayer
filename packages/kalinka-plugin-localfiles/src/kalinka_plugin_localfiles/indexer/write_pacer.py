"""When a scan writes the files it has read."""

from __future__ import annotations

import time
from typing import Callable


class WritePacer:
    """Decides when the files a scan has read are written, as one
    transaction.

    Writing each file on its own commits once per file; writing them all at
    the end keeps every other writer of the library waiting and shows no
    track until the scan is over. The pacer sizes each batch from how long
    the last one took to write, aiming at ``target_seconds`` a batch, so the
    write lock is held about as long on a slow card as on a fast disk, and
    writes whatever was read ``longest_wait`` seconds ago at the latest, so
    tracks keep reaching the library while it is read.

    @note Not thread-safe: one scan owns one pacer.
    """

    def __init__(
        self,
        *,
        target_seconds: float = 0.25,
        longest_wait: float = 1.0,
        first: int = 16,
        most: int = 512,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.size = first
        self._target = target_seconds
        self._longest_wait = longest_wait
        self._most = most
        self._clock = clock
        self._queued = 0
        self._oldest = 0.0

    def queued(self) -> bool:
        """Note one more file read; whether the batch should be written
        now."""
        if not self._queued:
            self._oldest = self._clock()
        self._queued += 1
        return self.waiting_too_long()

    def waiting_too_long(self) -> bool:
        """Whether the batch read so far should be written now, by its size
        or by the age of its oldest file."""
        return bool(self._queued) and (
            self._queued >= self.size
            or self._clock() - self._oldest >= self._longest_wait
        )

    def written(self, seconds: float) -> None:
        """Note the batch written, in ``seconds``, and size the next one."""
        self._queued = 0
        if seconds < self._target / 2:
            self.size = min(self._most, self.size * 2)
        elif seconds > self._target * 2:
            self.size = max(1, self.size // 2)
