"""Scan state shared by the server, librarian and embedder processes."""

import contextlib
import multiprocessing
import os
from typing import Iterator


class IndexerBusy:
    """Whether the indexer is reading or organizing files, so the embedder
    can keep off the cores until the library is usable.

    Shared across processes. Only one process holds it; a holder that dies
    without letting go stops counting, so a crashed librarian never leaves
    the embedder waiting.
    """

    def __init__(self) -> None:
        self._holder = multiprocessing.Value("i", 0)
        self._depth = 0

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        """Busy for as long as the outermost hold in this process lasts."""
        self._depth += 1
        if self._depth == 1:
            self._holder.value = os.getpid()
        try:
            yield
        finally:
            self._depth -= 1
            if self._depth == 0:
                self._holder.value = 0

    def is_held(self) -> bool:
        holder = self._holder.value
        return bool(holder) and _running(holder)


def _running(pid: int) -> bool:
    """Neither gone nor a zombie its parent has yet to reap."""
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rpartition(")")[2].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


class ScanControl:
    """One pending check, shared by the server and librarian processes."""

    def __init__(self):
        self.available = multiprocessing.Event()
        self.pending = multiprocessing.Event()
        self.scanning = multiprocessing.Event()
        self.busy = IndexerBusy()

    def request(self) -> None:
        """Coalesce requests until the worker starts the next check."""
        if not self.available.is_set():
            raise RuntimeError("The library indexer is unavailable")
        self.pending.set()
