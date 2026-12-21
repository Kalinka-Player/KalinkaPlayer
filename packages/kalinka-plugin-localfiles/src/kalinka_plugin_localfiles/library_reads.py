"""Library queries run off the event loop, a bounded number at a time."""

from __future__ import annotations

import asyncio
import copy
import threading
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, Hashable, Tuple

from kalinka_plugin_sdk.inputmodule import SourceUnavailableError

#: One core of a Pi 4 stays free for the event loop and playback.
_THREADS = 3
#: Above what an app opening a page of shelves asks for at once.
_MAX_OUTSTANDING = 32


@dataclass(eq=False)
class _Read:
    future: Future
    waiters: int = 0
    shared: bool = False


class LibraryReads:
    """Runs blocking library queries on a few threads of its own.

    A query cannot be interrupted, so a request that gives up leaves its query
    running. What keeps retries from piling up is that the same read asked for
    again joins the one under way, that a read nobody waits for any more is
    dropped if it has not started, and that a read stays counted until its
    query ends, however long ago its request did.

    @param threads How many queries run at once.
    @param max_outstanding How many may be running or waiting for a thread
        before further ones are refused.
    """

    def __init__(
        self, threads: int = _THREADS, max_outstanding: int = _MAX_OUTSTANDING
    ) -> None:
        self._pool = ThreadPoolExecutor(threads, thread_name_prefix="library-read")
        self._max_outstanding = max_outstanding
        self._outstanding = 0
        self._joinable: Dict[Tuple[Hashable, ...], _Read] = {}
        self._lock = threading.Lock()

    async def run(self, read: Callable[..., Any], *args: Hashable) -> Any:
        """``read(*args)``, or the result of the same call already under way.

        @raise SourceUnavailableError If too many reads are outstanding, or
            the library is closing.
        """
        key = (read, *args)
        call = self._join_or_start(key)
        try:
            await self._ended(call.future)
            result = call.future.result()
        except CancelledError:
            raise SourceUnavailableError("The library is restarting") from None
        finally:
            self._leave(key, call)
        # Callers may edit what they are given.
        return copy.deepcopy(result) if call.shared else result

    def forget(self) -> None:
        """Have reads from now on start afresh: the library was just changed,
        and one already under way may not see it."""
        with self._lock:
            self._joinable.clear()

    def close(self) -> None:
        """Refuse further reads and drop those not started."""
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _join_or_start(self, key: Tuple[Hashable, ...]) -> _Read:
        with self._lock:
            call = self._joinable.get(key)
            if call is not None:
                call.shared = True
                call.waiters += 1
                return call
            if self._outstanding >= self._max_outstanding:
                raise SourceUnavailableError(
                    "The library is busy. Try again in a moment."
                )
            try:
                future = self._pool.submit(key[0], *key[1:])
            except RuntimeError:
                raise SourceUnavailableError("The library is restarting") from None
            call = self._joinable[key] = _Read(future, waiters=1)
            self._outstanding += 1
        # Outside the lock: a finished future calls back at once, on this thread.
        future.add_done_callback(lambda _: self._settle(key, call))
        return call

    @staticmethod
    async def _ended(future: Future) -> None:
        """Wait for ``future`` without a cancelled wait cancelling it."""
        loop = asyncio.get_running_loop()
        ended = asyncio.Event()

        def wake(_: Future) -> None:
            try:
                loop.call_soon_threadsafe(ended.set)
            except RuntimeError:
                pass  # The loop closed; nobody is waiting.

        future.add_done_callback(wake)
        await ended.wait()

    def _leave(self, key: Tuple[Hashable, ...], call: _Read) -> None:
        with self._lock:
            call.waiters -= 1
            abandoned = call.waiters == 0 and not call.future.running()
            if abandoned:
                self._detach(key, call)
        if abandoned:
            call.future.cancel()

    def _settle(self, key: Tuple[Hashable, ...], call: _Read) -> None:
        with self._lock:
            self._outstanding -= 1
            self._detach(key, call)

    def _detach(self, key: Tuple[Hashable, ...], call: _Read) -> None:
        if self._joinable.get(key) is call:
            del self._joinable[key]
