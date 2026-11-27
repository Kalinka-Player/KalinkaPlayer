"""The first scan waits for the watches, so no folder is walked twice."""

import asyncio

import pytest

from kalinka_plugin_localfiles.indexer.startup_walk import StartupWalk


@pytest.mark.asyncio
async def test_the_scan_waits_until_every_storage_has_armed():
    walk = StartupWalk()
    walk.expect(2)
    waiting = asyncio.create_task(walk.until_armed())
    walk.armed()
    await asyncio.sleep(0)
    assert not waiting.done()
    walk.armed()
    await asyncio.wait_for(waiting, 1)


@pytest.mark.asyncio
async def test_with_nothing_to_arm_the_scan_does_not_wait():
    walk = StartupWalk(wait=60)
    walk.expect(0)
    await asyncio.wait_for(walk.until_armed(), 1)


@pytest.mark.asyncio
async def test_the_scan_waits_no_longer_than_a_while():
    walk = StartupWalk(wait=0.01)
    walk.expect(1)
    await asyncio.wait_for(walk.until_armed(), 1)


@pytest.mark.asyncio
async def test_a_root_the_walk_covers_needs_no_walk_of_its_own():
    walk = StartupWalk()
    walk.walk_begins(["/a", "/b"])
    assert await walk.walks(["/a", "/c"]) == {"/a"}


@pytest.mark.asyncio
async def test_each_root_is_answered_for_once():
    """One armed again later may have missed changes meanwhile."""
    walk = StartupWalk()
    walk.walk_begins(["/a"])
    await walk.walks(["/a"])
    assert await walk.walks(["/a"]) == set()


@pytest.mark.asyncio
async def test_only_the_first_walk_counts():
    walk = StartupWalk()
    walk.walk_begins(["/a"])
    walk.walk_begins(["/a", "/b"])
    assert await walk.walks(["/a", "/b"]) == {"/a"}


@pytest.mark.asyncio
async def test_a_walk_that_never_begins_covers_nothing():
    walk = StartupWalk(wait=0.01)
    assert await walk.walks(["/a"]) == set()
