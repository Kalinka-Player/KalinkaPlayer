"""Library queries run off the event loop, a bounded number at a time."""

from __future__ import annotations

import asyncio
import copy
import logging
import threading
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, Hashable, Optional, Tuple

from kalinka_plugin_sdk.inputmodule import SourceUnavailableError

logger = logging.getLogger(__name__.split(".")[-1])

#: One core of a Pi 4 stays free for the event loop and playback.
_THREADS = 3
#: Above what an app opening a page of shelves asks for at once.
_MAX_OUTSTANDING = 32
#: Well under what a request waits, so a log shows reads nearing it as well.
_SLOW_S = 2.0


@dataclass(eq=False)
class _Read:
    future: Future
    name: str
    asked_at: float
    waiters: int = 0
    shared: bool = False


class LibraryReads:
    """Runs blocking library queries on a few threads of its own.

    A query cannot be interrupted, so a request that gives up leaves its query
    running. What keeps retries from piling up is that the same read asked for
    again joins the one under way, that a read nobody waits for any more is
    dropped if it has not started, and that a read stays counted until its
    query ends, however long ago its request did.

    A slow read is logged with how long it waited for a thread and how long it
    ran, which tells a busy library from a slow disk.

    @param threads How many queries run at once.
    @param max_outstanding How many may be running or waiting for a thread
        before further ones are refused.
    @param slow_s How long a read may take, waiting included, before it is
        logged.
    """

    def __init__(
        self,
        threads: int = _THREADS,
        max_outstanding: int = _MAX_OUTSTANDING,
        slow_s: float = _SLOW_S,
    ) -> None:
        self._pool = ThreadPoolExecutor(threads, thread_name_prefix="library-read")
        self._max_outstanding = max_outstanding
        self._slow_s = slow_s
        self._outstanding = 0
        self._joinable: Dict[Tuple[Hashable, ...], _Read] = {}
        self._lock = threading.Lock()

    async def run(
        self, read: Callable[..., Any], *args: Hashable, name: Optional[str] = None
    ) -> Any:
        """``read(*args)``, or the result of the same call already under way.

        @param name What a log calls the read, the function's own name unless
            given. ``args`` are never logged: they hold what was searched for.
        @raise SourceUnavailableError If too many reads are outstanding, or
            the library is closing.
        """
        key = (read, *args)
        call = self._join_or_start(
            key, name or getattr(read, "__name__", type(read).__name__)
        )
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

    def _join_or_start(self, key: Tuple[Hashable, ...], name: str) -> _Read:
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
            asked_at = time.monotonic()
            try:
                future = self._pool.submit(self._timed, name, asked_at, *key)
            except RuntimeError:
                raise SourceUnavailableError("The library is restarting") from None
            call = self._joinable[key] = _Read(future, name, asked_at, waiters=1)
            self._outstanding += 1
        # Outside the lock: a finished future calls back at once, on this thread.
        future.add_done_callback(lambda _: self._settle(key, call))
        return call

    def _timed(
        self, name: str, asked_at: float, read: Callable[..., Any], *args: Hashable
    ) -> Any:
        started_at = time.monotonic()
        try:
            return read(*args)
        finally:
            ended_at = time.monotonic()
            if ended_at - asked_at >= self._slow_s:
                logger.info(
                    "Slow library read: %s waited %.1fs, ran %.1fs",
                    name,
                    started_at - asked_at,
                    ended_at - started_at,
                )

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
        if abandoned and call.future.cancel():
            waited = time.monotonic() - call.asked_at
            if waited >= self._slow_s:
                logger.info(
                    "Slow library read: %s waited %.1fs, never ran", call.name, waited
                )

    def _settle(self, key: Tuple[Hashable, ...], call: _Read) -> None:
        with self._lock:
            self._outstanding -= 1
            self._detach(key, call)

    def _detach(self, key: Tuple[Hashable, ...], call: _Read) -> None:
        if self._joinable.get(key) is call:
            del self._joinable[key]
