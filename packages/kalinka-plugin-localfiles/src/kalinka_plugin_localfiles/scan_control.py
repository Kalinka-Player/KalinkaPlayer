"""Scan state shared by the server, librarian and embedder processes."""

import contextlib
import ctypes
import multiprocessing
import os
from typing import Iterator, Optional


class SharedFlag:
    """A flag several processes set and read without a lock.

    The librarian runs under ``SCHED_IDLE``: a lock it held when the
    scheduler put it aside would keep the server's event loop waiting for
    as long as every core stayed busy.
    """

    def __init__(self) -> None:
        self._value = multiprocessing.RawValue(ctypes.c_bool, False)

    def set(self) -> None:
        self._value.value = True

    def clear(self) -> None:
        self._value.value = False

    def is_set(self) -> bool:
        return self._value.value


class IndexerBusy:
    """Whether the indexer is reading or organizing files, so the embedder
    can keep off the cores until the library is usable.

    Shared by the librarian and the embedder, both under ``SCHED_IDLE``, so
    its lock never keeps normal-priority work waiting. Only one process
    holds it; a holder that dies without letting go stops counting, even
    once its process id is reused, so a crashed librarian never leaves the
    embedder waiting.
    """

    def __init__(self) -> None:
        # The holder's process id and start time; zeros while nobody holds it.
        self._holder = multiprocessing.Array(ctypes.c_ulonglong, 2)
        self._depth = 0

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        """Busy for as long as the outermost hold in this process lasts."""
        self._depth += 1
        if self._depth == 1:
            pid = os.getpid()
            self._holder[:] = [pid, _started(pid) or 0]
        try:
            yield
        finally:
            self._depth -= 1
            if self._depth == 0:
                self._holder[:] = [0, 0]

    def is_held(self) -> bool:
        pid, started = self._holder[:]
        return bool(pid) and _started(pid) == started


def _started(pid: int) -> Optional[int]:
    """When the process started, in clock ticks since boot; None once it
    has ended, a zombie its parent has yet to reap included."""
    try:
        with open(f"/proc/{pid}/stat") as stat:
            fields = stat.read().rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return None if fields[0] == "Z" else int(fields[19])


class ScanControl:
    """One pending check, shared by the server and librarian processes."""

    def __init__(self):
        self.available = SharedFlag()
        self.pending = SharedFlag()
        self.scanning = SharedFlag()
        self.busy = IndexerBusy()

    def request(self) -> None:
        """Coalesce requests until the worker starts the next check."""
        if not self.available.is_set():
            raise RuntimeError("The library indexer is unavailable")
        self.pending.set()
