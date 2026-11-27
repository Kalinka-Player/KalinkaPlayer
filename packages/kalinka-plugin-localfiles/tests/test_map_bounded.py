"""Work over many items, a few at a time, as the cover passes do."""

import asyncio

import pytest

from kalinka_plugin_localfiles.worker_utils import map_bounded


@pytest.mark.asyncio
async def test_the_results_come_in_the_items_order():
    async def slower_for_earlier(n):
        await asyncio.sleep(0.01 * (5 - n))
        return n * 10

    assert await map_bounded([1, 2, 3, 4], slower_for_earlier, 4) == [10, 20, 30, 40]


@pytest.mark.asyncio
async def test_no_more_than_the_limit_run_at_once():
    running = peak = 0

    async def counted(_):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    await map_bounded(range(10), counted, 3)

    assert peak == 3


@pytest.mark.asyncio
async def test_the_first_failure_is_raised_as_it_was_and_the_rest_stop():
    started = []

    async def fails_on_two(n):
        started.append(n)
        if n == 2:
            raise ValueError("two")
        await asyncio.sleep(0.05)

    with pytest.raises(ValueError, match="two"):
        await map_bounded(list(range(10)), fails_on_two, 2)
    assert len(started) < 10


@pytest.mark.asyncio
async def test_nothing_to_do_is_done_at_once():
    async def never(_):
        raise AssertionError("ran")

    assert await map_bounded([], never, 4) == []
