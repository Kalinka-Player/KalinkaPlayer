"""MusicBrainz pacing: request *starts* are spaced, round-trips overlap.

musicbrainzngs resends a request MusicBrainz answered with a 5xx, so pacing
its calls is not enough: ``mb_client`` paces the opener every attempt goes
through. These tests drive the library's own retry loop with a stub opener, on
a clock that only its sleeps move, so none waits out an interval.
"""

from __future__ import annotations

import asyncio
import io
import threading
import types
import urllib.error

import musicbrainzngs
import pytest

from kalinka_plugin_localfiles.enricher import mb_client
from kalinka_plugin_localfiles.enricher.mb_client import mb_call

INTERVAL = 1.0

# Bounds only a failure, a call that never gets to run; passing never waits on it.
DEADLOCK = 5.0


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def time(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.now += delay


class _Service:
    """An opener that answers 503 to its first ``failures`` requests and
    records when each one was sent."""

    def __init__(self, clock: _Clock, starts: list, failures: int = 0) -> None:
        self._clock = clock
        self._starts = starts
        self._failures = failures

    def open(self, request):
        self._starts.append(self._clock.now)
        if self._failures:
            self._failures -= 1
            raise urllib.error.HTTPError("url", 503, "busy", hdrs=None, fp=None)
        return io.BytesIO(b"answer")


def _send(service) -> bytes:
    return musicbrainzngs.musicbrainz._safe_read(service, None)


@pytest.fixture
def clock(monkeypatch):
    """The pacer's clock, which the library's back-off between retries moves too."""
    clock = _Clock()
    monkeypatch.setattr(
        mb_client,
        "_pacer",
        mb_client._Pacer(INTERVAL, clock=clock.time, sleep=clock.sleep),
    )
    monkeypatch.setattr(
        musicbrainzngs.musicbrainz, "time", types.SimpleNamespace(sleep=clock.sleep)
    )
    return clock


def test_library_rate_limiting_is_disabled():
    """Ours replaces it; leaving both on would serialise every request
    behind the library's lock again."""
    assert musicbrainzngs.musicbrainz.do_rate_limit is False


def test_starts_are_spaced(clock):
    starts = []
    for _ in range(4):
        assert _send(_Service(clock, starts)) == b"answer"

    assert starts == [100.0, 101.0, 102.0, 103.0]


def test_a_late_start_does_not_shorten_the_next_gap():
    clock = _Clock()
    pacer = mb_client._Pacer(
        INTERVAL, clock=clock.time, sleep=lambda delay: clock.sleep(delay + 0.75)
    )
    starts = []
    for _ in range(3):
        pacer.wait_turn()
        starts.append(clock.now)

    assert starts == [100.0, 101.75, 103.5]


def test_a_retry_takes_its_own_turn_among_other_lookups(clock, monkeypatch):
    """Another lookup is sent just as each back-off ends, so an unpaced retry
    would go out in the same instant."""
    starts = []

    def back_off(delay):
        clock.sleep(delay)
        _send(_Service(clock, starts))

    monkeypatch.setattr(musicbrainzngs.musicbrainz.time, "sleep", back_off)

    assert _send(_Service(clock, starts, failures=3)) == b"answer"

    assert len(starts) == 7
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    assert min(gaps) >= INTERVAL


def test_repeated_503s_still_end_as_a_network_error(clock):
    """The plugins read it as MusicBrainz being unreachable."""
    starts = []
    with pytest.raises(musicbrainzngs.NetworkError):
        _send(_Service(clock, starts, failures=100))

    assert len(starts) == 8


@pytest.mark.asyncio
async def test_slow_requests_overlap(clock):
    """A slow response must not hold back the next request's start: the first
    call returns only once the second has been sent."""
    second_sent = threading.Event()

    class _Slow:
        def open(self, request):
            assert second_sent.wait(DEADLOCK)
            return io.BytesIO(b"slow")

    class _Second:
        def open(self, request):
            second_sent.set()
            return io.BytesIO(b"second")

    answers = await asyncio.gather(mb_call(_send, _Slow()), mb_call(_send, _Second()))

    assert answers == [b"slow", b"second"]


@pytest.mark.asyncio
async def test_calls_in_flight_are_capped():
    release = threading.Event()
    running = threading.Semaphore(0)

    def hold():
        running.release()
        assert release.wait(DEADLOCK)

    calls = [
        asyncio.ensure_future(mb_call(hold))
        for _ in range(mb_client._MAX_IN_FLIGHT + 1)
    ]
    for _ in range(mb_client._MAX_IN_FLIGHT):
        assert await asyncio.to_thread(running.acquire, timeout=DEADLOCK)
    try:
        assert not running.acquire(blocking=False)
    finally:
        release.set()
        await asyncio.gather(*calls)


@pytest.mark.asyncio
async def test_exceptions_propagate_unchanged():
    """The plugins classify MB errors as verdicts or transient failures, so
    the wrapper must not wrap or swallow them."""

    def boom():
        raise musicbrainzngs.NetworkError("down")

    with pytest.raises(musicbrainzngs.NetworkError):
        await mb_call(boom)


@pytest.mark.asyncio
async def test_arguments_are_forwarded():
    def echo(*args, **kwargs):
        return args, kwargs

    assert await mb_call(echo, "a", limit=20) == (("a",), {"limit": 20})
