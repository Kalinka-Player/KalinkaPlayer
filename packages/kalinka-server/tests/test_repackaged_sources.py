"""A DASH source served to a renderer as an MP4 file, on a route of its own."""

import asyncio
import gc
import io
import weakref

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from kalinka_plugin_sdk.inputmodule import (
    ContentInfo,
    DirectUrl,
    ModuleAsset,
    SourceUnavailableError,
    TrackSource,
)
from kalinka_server import repackaged_sources
from kalinka_server.repackaged_sources import (
    RepackagedSources,
    register_repackaged_route,
    repackaged_url,
)

from tests.dash_store import HOST, DashStore
from tests.test_dash_remux import _whole_file

DASH = "application/dash+xml"


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    gc.collect()


class Module:
    """An input module that keeps one manifest, as TIDAL keeps a track's."""

    def __init__(self, manifest: bytes):
        self.manifest = manifest
        self.asked: list[str] = []
        self.failure: Exception | None = None

    async def get_content_info(self, asset_id: str):
        self.asked.append(asset_id)
        if self.failure is not None:
            raise self.failure
        return ContentInfo(
            mime_type=DASH,
            reader=lambda: io.BytesIO(self.manifest),
            size=len(self.manifest),
        )


@pytest.fixture
def store():
    return DashStore("16")


@pytest.fixture
def module(store):
    # A module's manifest came from nowhere a link could be relative to.
    absolute = store.files["manifest.mpd"].replace(
        b'initialization="', f'initialization="{HOST}/t1/'.encode()
    )
    return Module(absolute.replace(b'media="', f'media="{HOST}/t1/'.encode()))


@pytest.fixture
async def sources(store, module):
    registry = RepackagedSources(
        lambda name: module if name == "tidal" else None, http=store.client()
    )
    yield registry
    await registry.close()


@pytest.fixture
async def client(sources):
    app = FastAPI()
    register_repackaged_route(app, sources)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://core"
    ) as http:
        yield http


def _direct(store: DashStore) -> TrackSource:
    return TrackSource(source=DirectUrl(url=store.manifest_url), format=DASH)


def _asset(module: str = "tidal") -> TrackSource:
    return TrackSource(
        source=ModuleAsset(module=module, asset_id="dash-1"), format=DASH
    )


def _path(route) -> str:
    return f"{repackaged_sources.ROUTE_PREFIX}/{route.id}"


def test_a_route_is_addressed_on_the_interface_the_renderer_dialed(sources, store):
    route = sources.bind(_direct(store))
    assert (
        repackaged_url(("10.0.0.1", 8000), route.id)
        == f"http://10.0.0.1:8000/repackaged/{route.id}"
    )


async def test_the_whole_file_is_served_as_mp4(sources, client, store):
    response = await client.get(_path(sources.bind(_direct(store))))
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mp4"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.content == _whole_file(store)


async def test_a_range_is_answered_with_its_place_in_the_file(sources, client, store):
    expected = _whole_file(store)
    response = await client.get(
        _path(sources.bind(_direct(store))), headers={"Range": "bytes=40000-40999"}
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 40000-40999/{len(expected)}"
    assert response.content == expected[40000:41000]


async def test_head_says_what_get_would(sources, client, store):
    response = await client.head(_path(sources.bind(_direct(store))))
    assert response.status_code == 200
    assert response.headers["content-length"] == str(len(_whole_file(store)))
    assert response.content == b""


async def test_a_range_past_the_end_is_refused_with_the_length(sources, client, store):
    response = await client.get(
        _path(sources.bind(_direct(store))), headers={"Range": "bytes=99999999-"}
    )
    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{len(_whole_file(store))}"


async def test_a_modules_manifest_is_read_through_the_module(
    sources, client, store, module
):
    response = await client.get(_path(sources.bind(_asset())))
    assert response.content == _whole_file(store)
    assert module.asked == ["dash-1"]


async def test_links_that_ran_out_are_replaced_by_asking_the_module_again(
    sources, client, store, module
):
    route = sources.bind(_asset())
    await client.head(_path(route))
    store.token = "t2"
    module.manifest = module.manifest.replace(b"/t1/", b"/t2/")
    response = await client.get(_path(route))
    assert response.content == _whole_file(store)
    assert module.asked == ["dash-1", "dash-1"]


async def test_a_route_nobody_bound_is_gone(client):
    assert (await client.get("/repackaged/nothing")).status_code == 410


async def test_a_retired_route_is_gone(sources, client, store):
    route = sources.bind(_direct(store))
    sources.retire(route.id)
    assert (await client.get(_path(route))).status_code == 410


async def test_a_source_that_cannot_be_played_is_final(sources, client, store):
    store.files["manifest.mpd"] = b"<MPD/>"
    response = await client.get(_path(sources.bind(_direct(store))))
    assert response.status_code == 415


async def test_a_store_that_does_not_answer_is_worth_another_try(
    sources, client, store
):
    store.failing = 500
    route = sources.bind(_direct(store))
    response = await client.get(_path(route))
    assert response.status_code == 503
    assert response.headers["retry-after"] == "2"
    store.failing = None
    assert (await client.get(_path(route))).status_code == 200


async def test_a_module_that_cannot_serve_says_why(sources, client, module):
    module.failure = SourceUnavailableError("TIDAL is signed out")
    response = await client.get(_path(sources.bind(_asset())))
    assert response.status_code == 503
    assert response.json()["detail"] == "TIDAL is signed out"


async def test_a_modules_own_failure_is_not_told_in_its_words(sources, client, module):
    module.failure = RuntimeError("https://cdn.test/manifest?key=secret")
    response = await client.get(_path(sources.bind(_asset())))
    assert response.status_code == 503
    assert "secret" not in response.text


async def test_a_module_that_is_not_set_up_cannot_serve(sources, client):
    response = await client.get(_path(sources.bind(_asset("qobuz"))))
    assert response.status_code == 503


async def test_a_segment_that_fails_before_any_byte_is_worth_another_try(
    sources, client, store
):
    route = sources.bind(_direct(store))
    await client.head(_path(route))
    store.failing = 500
    size = len(_whole_file(store))
    response = await client.get(_path(route), headers={"Range": f"bytes={size - 10}-"})
    assert response.status_code == 503


async def test_only_the_latest_routes_are_kept(sources, client, store):
    first = sources.bind(_direct(store))
    for _ in range(8):
        latest = sources.bind(_direct(store))
    assert (await client.head(_path(first))).status_code == 410
    assert (await client.head(_path(latest))).status_code == 200


async def test_nothing_is_kept_of_a_route_dropped_for_room(sources, store):
    first = sources.bind(_direct(store))
    await first.file.prepare()
    kept = weakref.ref(first.file)
    del first
    for _ in range(8):
        sources.bind(_direct(store))
    await _settle()
    assert kept() is None


async def test_a_manifest_at_an_address_no_client_can_ask_is_final(sources, client):
    bad = TrackSource(
        source=DirectUrl(url="http://host:port/manifest.mpd"), format=DASH
    )
    assert (await client.get(_path(sources.bind(bad)))).status_code == 415


async def test_a_route_in_use_outlives_ones_bound_after_it(sources, client, store):
    playing = sources.bind(_direct(store))
    for _ in range(7):
        sources.bind(_direct(store))
        assert (await client.head(_path(playing))).status_code == 200
    sources.bind(_direct(store))
    assert (await client.head(_path(playing))).status_code == 200
