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


def test_a_root_the_first_scan_indexed_needs_no_walk_of_its_own():
    walk = StartupWalk()
    walk.walk_begins(["/a", "/b"])
    walk.indexed(["/a", "/b"])
    walk.scan_ends()
    assert walk.missed(["/a", "/c"]) == {"/c"}


def test_nothing_is_known_until_the_first_scan_ends():
    walk = StartupWalk()
    walk.walk_begins(["/a"])
    walk.indexed(["/a"])
    assert walk.missed(["/a"]) is None


def test_a_root_the_first_scan_did_not_finish_is_walked_again():
    """It may have failed part-way, and changes made while the server was
    down are in no watch."""
    walk = StartupWalk()
    walk.walk_begins(["/a"])
    walk.scan_ends()
    assert walk.missed(["/a"]) == {"/a"}


def test_each_root_is_answered_for_once():
    """One armed again later may have missed changes meanwhile."""
    walk = StartupWalk()
    walk.walk_begins(["/a"])
    walk.indexed(["/a"])
    walk.scan_ends()
    assert walk.missed(["/a"]) == set()
    assert walk.missed(["/a"]) == {"/a"}


def test_only_the_first_walk_counts():
    walk = StartupWalk()
    walk.walk_begins(["/a"])
    walk.walk_begins(["/a", "/b"])
    walk.indexed(["/a", "/b"])
    walk.scan_ends()
    assert walk.missed(["/a", "/b"]) == {"/b"}


def test_a_later_scan_covers_nothing():
    walk = StartupWalk()
    walk.walk_begins(["/a"])
    walk.scan_ends()
    walk.indexed(["/a"])
    assert walk.missed(["/a"]) == {"/a"}


def test_a_first_scan_that_never_walked_covers_nothing():
    walk = StartupWalk()
    walk.scan_ends()
    assert walk.missed(["/a"]) == {"/a"}
