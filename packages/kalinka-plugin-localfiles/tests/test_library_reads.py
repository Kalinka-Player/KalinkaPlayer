"""Library reads: bounded, joined when repeated, and off the event loop."""

import asyncio
import threading

import pytest
from kalinka_plugin_sdk.inputmodule import SourceUnavailableError

from kalinka_plugin_localfiles.library_reads import LibraryReads


class _Query:
    """A read that runs until released, counting how often it was run."""

    def __init__(self):
        self.runs = []
        self.started = threading.Event()
        self.released = threading.Event()

    def __call__(self, *args):
        self.runs.append(args)
        self.started.set()
        assert self.released.wait(5)
        return list(args)


@pytest.fixture
def query():
    query = _Query()
    yield query
    query.released.set()


async def _until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.001)


async def _give_up(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_the_event_loop_runs_while_a_read_is_slow(query):
    reads = LibraryReads()
    task = asyncio.create_task(reads.run(query, 1))
    await _until(query.started.is_set)
    await asyncio.sleep(0)
    assert not task.done()
    query.released.set()
    assert await task == [1]


@pytest.mark.asyncio
async def test_retries_after_giving_up_join_the_read_still_running(query):
    reads = LibraryReads()
    for _ in range(20):
        task = asyncio.create_task(reads.run(query, "recent"))
        await _until(query.started.is_set)
        await asyncio.sleep(0)
        await _give_up(task)
    last = asyncio.create_task(reads.run(query, "recent"))
    await asyncio.sleep(0)
    query.released.set()
    assert await last == ["recent"]
    assert query.runs == [("recent",)]


@pytest.mark.asyncio
async def test_a_read_too_many_is_refused_until_a_query_ends(query):
    reads = LibraryReads(threads=1, max_outstanding=2)
    tasks = [asyncio.create_task(reads.run(query, n)) for n in range(2)]
    await _until(query.started.is_set)
    with pytest.raises(SourceUnavailableError, match="busy"):
        await reads.run(query, 2)
    query.released.set()
    assert await asyncio.gather(*tasks) == [[0], [1]]
    assert await reads.run(query, 2) == [2]


@pytest.mark.asyncio
async def test_a_running_query_counts_after_its_request_gave_up(query):
    reads = LibraryReads(threads=1, max_outstanding=1)
    task = asyncio.create_task(reads.run(query, 0))
    await _until(query.started.is_set)
    await _give_up(task)
    with pytest.raises(SourceUnavailableError):
        await reads.run(query, 1)


@pytest.mark.asyncio
async def test_a_read_given_up_before_it_starts_never_runs(query):
    reads = LibraryReads(threads=1, max_outstanding=2)
    first = asyncio.create_task(reads.run(query, "first"))
    await _until(query.started.is_set)
    for _ in range(5):
        waiting = asyncio.create_task(reads.run(query, "waiting"))
        await asyncio.sleep(0)
        await _give_up(waiting)
    query.released.set()
    await first
    assert await reads.run(query, "next") == ["next"]
    assert query.runs == [("first",), ("next",)]


@pytest.mark.asyncio
async def test_one_of_two_requests_giving_up_leaves_the_other_its_answer(query):
    reads = LibraryReads(threads=1)
    blocker = asyncio.create_task(reads.run(query, "blocker"))
    await _until(query.started.is_set)
    one, other = (asyncio.create_task(reads.run(query, "same")) for _ in range(2))
    await asyncio.sleep(0)
    await _give_up(one)
    query.released.set()
    assert await other == ["same"]
    await blocker


@pytest.mark.asyncio
async def test_joined_requests_each_get_a_result_of_their_own(query):
    reads = LibraryReads()
    tasks = [asyncio.create_task(reads.run(query, 1)) for _ in range(2)]
    await _until(query.started.is_set)
    query.released.set()
    one, other = await asyncio.gather(*tasks)
    one.append("edited")
    assert other == [1]


@pytest.mark.asyncio
async def test_a_read_after_a_change_does_not_join_one_from_before_it(query):
    reads = LibraryReads()
    before = asyncio.create_task(reads.run(query, 1))
    await _until(query.started.is_set)
    reads.forget()
    after = asyncio.create_task(reads.run(query, 1))
    await _until(lambda: len(query.runs) == 2)
    query.released.set()
    assert await asyncio.gather(before, after) == [[1], [1]]


@pytest.mark.asyncio
async def test_an_error_reaches_the_request_and_frees_its_place():
    def failing():
        raise LookupError("gone")

    reads = LibraryReads(max_outstanding=1)
    for _ in range(3):
        with pytest.raises(LookupError, match="gone"):
            await reads.run(failing)


@pytest.mark.asyncio
async def test_closing_refuses_new_reads_and_drops_waiting_ones(query):
    reads = LibraryReads(threads=1)
    running = asyncio.create_task(reads.run(query, "running"))
    await _until(query.started.is_set)
    waiting = asyncio.create_task(reads.run(query, "waiting"))
    await asyncio.sleep(0)
    reads.close()
    with pytest.raises(SourceUnavailableError):
        await waiting
    with pytest.raises(SourceUnavailableError):
        await reads.run(query, "new")
    query.released.set()
    assert await running == ["running"]
