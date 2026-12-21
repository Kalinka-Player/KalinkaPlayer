"""TimeLimitedInputModule enforces the SDK latency contract server-side."""

import asyncio
import runpy
import typing

import pytest

from kalinka_plugin_sdk.datamodel import BrowseItemList
from kalinka_plugin_sdk.inputmodule import InputModule

from kalinka_server import module_timeout
from kalinka_server.module_timeout import _PROTOCOL_METHODS, TimeLimitedInputModule


class SlowModule(InputModule):
    def module_name(self) -> str:
        return "slowpoke"

    async def search(self, type, query, offset=0, limit=50) -> BrowseItemList:
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    async def browse(self, entity_id, offset=0, limit=50, filter=None):
        return BrowseItemList(offset=offset, limit=limit, total=0, items=[])

    # Not part of the InputModule protocol — the server calls this via
    # hasattr, so it reaches the proxy through __getattr__, not __init__.
    async def get_indexer_status(self):
        await asyncio.sleep(30)
        raise AssertionError("unreachable")


def _proxy(timeout_s: float) -> TimeLimitedInputModule:
    return TimeLimitedInputModule(SlowModule(), "slowpoke", timeout_s=timeout_s)


async def test_overrunning_call_raises_timeout_with_context():
    proxy = _proxy(0.05)
    with pytest.raises(TimeoutError, match="slowpoke.search exceeded"):
        await proxy.search(None, "q")


async def test_fast_call_passes_through():
    proxy = _proxy(0.05)
    result = await proxy.browse(None)
    assert isinstance(result, BrowseItemList)


async def test_non_protocol_async_method_is_also_budgeted():
    # get_indexer_status isn't a protocol method, so it comes through
    # __getattr__ — it must still be subject to the per-call budget.
    proxy = _proxy(0.05)
    with pytest.raises(TimeoutError, match="slowpoke.get_indexer_status exceeded"):
        await proxy.get_indexer_status()


async def test_sync_attributes_and_protocol_check_pass_through():
    proxy = _proxy(0.05)
    assert proxy.module_name() == "slowpoke"
    # The server gates modules with isinstance against the runtime-checkable
    # protocol; the proxy must remain indistinguishable there.
    assert isinstance(proxy, InputModule)


def _implementing(names):
    return type("Stub", (), {name: lambda self: None for name in names})()


def test_bound_members_are_exactly_what_the_protocol_check_requires():
    # typing's private protocol attributes differ between versions; isinstance doesn't.
    members = set(_PROTOCOL_METHODS)
    assert isinstance(_implementing(members), InputModule)
    for name in members:
        assert not isinstance(_implementing(members - {name}), InputModule), name


def test_module_loads_on_a_python_without_protocol_attrs(monkeypatch):
    # 3.10 and 3.11 have no __protocol_attrs__, not even on Protocol.
    monkeypatch.delattr(InputModule, "__protocol_attrs__", raising=False)
    monkeypatch.delattr(typing.Protocol, "__protocol_attrs__", raising=False)
    namespace = runpy.run_path(module_timeout.__file__)
    assert namespace["_PROTOCOL_METHODS"] == _PROTOCOL_METHODS


class SlowSourceModule(SlowModule):
    async def get_track_source(self, track_id):
        await asyncio.sleep(0.2)
        return track_id


async def test_a_track_source_has_the_longer_budget():
    proxy = TimeLimitedInputModule(SlowSourceModule(), "slowpoke", timeout_s=0.05)
    assert await proxy.get_track_source("t1") == "t1"


async def test_a_track_source_is_still_bounded(monkeypatch):
    monkeypatch.setattr(module_timeout, "TRACK_SOURCE_TIMEOUT_S", 0.05)
    proxy = TimeLimitedInputModule(SlowSourceModule(), "slowpoke", timeout_s=3)
    with pytest.raises(TimeoutError, match="slowpoke.get_track_source exceeded"):
        await proxy.get_track_source("t1")


async def test_inherited_default_get_all_is_also_budgeted():
    # get_all is inherited from the SDK protocol default; through the proxy
    # it must still be subject to the same per-call budget.
    proxy = _proxy(0.05)
    from kalinka_plugin_sdk.datamodel import EntityId, EntityType

    eid = EntityId(id="x", type=EntityType.ARTIST, source="slowpoke")
    # Default get_all -> self.get, which SlowModule doesn't define -> the
    # protocol stub returns None; the call must complete, not hang.
    out = await proxy.get_all([eid])
    assert out == []


class _HeldModule(SlowModule):
    """Answers browse only once the test lets it."""

    def __init__(self):
        self.release = asyncio.Event()

    async def browse(self, entity_id, offset=0, limit=50, filter=None):
        await self.release.wait()
        return BrowseItemList(offset=offset, limit=limit, total=0, items=[])


async def test_a_closed_proxy_refuses_new_calls_as_the_source_being_away():
    from kalinka_plugin_sdk.inputmodule import SourceUnavailableError

    proxy = _proxy(1.0)
    proxy.close()

    with pytest.raises(SourceUnavailableError, match="is restarting"):
        await proxy.browse(None)
    with pytest.raises(SourceUnavailableError):
        await proxy.get_indexer_status()


async def test_drain_waits_for_the_calls_under_way():
    module = _HeldModule()
    proxy = TimeLimitedInputModule(module, "held", timeout_s=5.0)
    call = asyncio.create_task(proxy.browse(None))
    await asyncio.sleep(0)
    proxy.close()

    assert await proxy.drain(0.05) is False
    module.release.set()
    assert await proxy.drain(1.0) is True
    assert isinstance(await call, BrowseItemList)


async def test_only_library_reads_get_more_time(monkeypatch):
    class Searching(SlowModule):
        async def search(self, *args):
            await asyncio.sleep(0.05)
            return "names"

        async def ai_search(self, *args):
            await asyncio.sleep(0.05)
            return "suggestions"

        async def browse(self, *args):
            await asyncio.sleep(0.05)
            return "listing"

    monkeypatch.setattr(module_timeout, "PLUGIN_CALL_TIMEOUT_S", 0.01)
    monkeypatch.setattr(module_timeout, "LIBRARY_READ_TIMEOUT_S", 1)
    library = TimeLimitedInputModule(Searching(), "localfiles")
    assert await library.search(None, "Björk") == "names"
    assert await library.ai_search("smooth jazz for deep focus") == "suggestions"
    assert await library.browse(None) == "listing"
    with pytest.raises(TimeoutError):
        await library.get_indexer_status()
    other = TimeLimitedInputModule(Searching(), "jamendo")
    with pytest.raises(TimeoutError):
        await other.search(None, "Björk")
    with pytest.raises(TimeoutError):
        await other.browse(None)
    with pytest.raises(TimeoutError):
        await other.ai_search("smooth jazz for deep focus")


async def test_a_library_search_still_has_a_deadline(monkeypatch):
    monkeypatch.setattr(module_timeout, "LIBRARY_READ_TIMEOUT_S", 0.01)
    library = TimeLimitedInputModule(SlowModule(), "localfiles")
    with pytest.raises(TimeoutError, match="localfiles.search exceeded"):
        await library.search(None, "Björk")
    assert await library.drain(0.1)
