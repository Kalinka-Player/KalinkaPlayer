"""Paced access to the MusicBrainz web service.

This module owns the whole access policy: it spaces request *starts* one
second apart (MusicBrainz's published limit for anonymous clients), and
:func:`mb_call` runs the blocking call in a worker thread.

musicbrainzngs has its own limiter, but it holds a lock around the whole call,
so concurrent callers execute strictly one at a time, and it counts a call
once however often the library resends it after a 5xx. This module disables it
and paces the library's opener instead: every HTTP request takes a turn,
retries included, while round-trips overlap.
"""

from __future__ import annotations

import asyncio
import functools
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import musicbrainzngs

# Request starts, in seconds. MusicBrainz allows an anonymous client roughly
# one request per second averaged over time.
_MIN_INTERVAL = 1.0

# Ceiling on calls in flight at once. Pacing alone keeps this near 1-2;
# the cap only matters when responses turn slow, and keeps us from holding a
# pile of connections open against one host.
_MAX_IN_FLIGHT = 4


class _Pacer:
    """Lets one request start every ``min_interval``, whichever thread sends it.

    @param clock A monotonic clock, in seconds.
    @param sleep Blocks the calling thread for that clock's seconds.
    """

    def __init__(
        self,
        min_interval: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_start = float("-inf")

    def wait_turn(self) -> None:
        """Block until the caller may send its request."""
        with self._lock:
            now = self._clock()
            if now < self._next_start:
                self._sleep(self._next_start - now)
                now = self._clock()
            # Counted from the actual start: a late one must not shorten the next gap.
            self._next_start = now + self._min_interval


_pacer = _Pacer(_MIN_INTERVAL)

# Its own threads, so a wait here never takes one from the rest of the server.
_requests = ThreadPoolExecutor(_MAX_IN_FLIGHT, thread_name_prefix="musicbrainz")


class _PacedOpener:
    """A URL opener whose every request waits its turn."""

    def __init__(self, opener) -> None:
        self._opener = opener

    def open(self, *args, **kwargs):
        _pacer.wait_turn()
        return self._opener.open(*args, **kwargs)


def _take_over_pacing() -> None:
    """Replace musicbrainzngs' per-call limiter with a per-request one.

    Its retry loop is private to ``_safe_read``, which is handed the opener it
    sends every attempt through.
    """
    library = musicbrainzngs.musicbrainz
    safe_read = library._safe_read

    @functools.wraps(safe_read)
    def paced_read(opener, *args, **kwargs):
        return safe_read(_PacedOpener(opener), *args, **kwargs)

    library._safe_read = paced_read
    musicbrainzngs.set_rate_limit(False)


_take_over_pacing()


def set_user_agent(user_agent: str) -> None:
    """Identify this client to MusicBrainz, which rejects anonymous callers.

    musicbrainzngs keeps the identification on the module, so whichever
    plugin is constructed first supplies it for every caller. Each plugin
    that reaches MusicBrainz sets it, rather than relying on another plugin
    being enabled.

    @param user_agent A ``name/version (contact)`` string, split into the
        three parts musicbrainzngs takes separately.
    """
    name, _, rest = user_agent.partition("/")
    version, _, contact = rest.partition(" ")
    musicbrainzngs.set_useragent(
        name.strip() or "Kalinka", version.strip() or "1.0", contact.strip("() ")
    )


async def mb_call(fn, *args, **kwargs):
    """Await one MusicBrainz call, executed off the event loop.

    ``fn`` is the musicbrainzngs function (``search_artists``,
    ``get_release_by_id``, …); exceptions propagate to the caller unchanged,
    so the plugins keep classifying them as verdicts or transient failures.
    """
    return await asyncio.get_running_loop().run_in_executor(
        _requests, functools.partial(fn, *args, **kwargs)
    )
