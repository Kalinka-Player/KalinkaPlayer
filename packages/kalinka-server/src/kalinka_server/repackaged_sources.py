"""Sources served to a renderer in another container than they are kept in.

A renderer that does not play DASH is given the presentation as one MP4 file
(:mod:`dash_remux`). Each stream gets a route of its own here, bound when the
source is appended and retired when the stream goes, as live audio routes
are: nothing a client sends names what is fetched.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import AsyncIterator, Callable, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request
from starlette.responses import StreamingResponse

from kalinka_plugin_sdk.inputmodule import (
    ContentInfo,
    DirectUrl,
    InputModule,
    ModuleAsset,
    SourceUnavailableError,
    TrackSource,
)

from . import ranged_content
from .dash_manifest import UnsupportedManifest
from .dash_remux import ManifestLoader, RemuxedDash, UpstreamUnavailable
from .media_formats import MP4
from .mp4_remux import UnsupportedMedia
from .netutils import server_base_url

logger = logging.getLogger(__name__.split(".")[-1])

ROUTE_PREFIX = "/repackaged"

_MAX_MANIFEST_BYTES = 1024 * 1024
# The file's header takes one read of every segment, and an audio element
# takes a refusal as final: a long track on a slow link is waited for.
_PREPARE_TIMEOUT_S = 60.0
_HTTP_TIMEOUT_S = 10.0
# A queue keeps two streams bound, the one playing and the one after it. The
# rest are streams that played to their end, which nobody retires: they are
# dropped oldest first, and with them all that was kept of the track.
_CAPACITY = 8

_RETRY = {"Retry-After": "2"}


class RepackagedRoute:
    """One stream's file, addressed by an id nobody can guess."""

    def __init__(self, file: RemuxedDash):
        self.id = uuid.uuid4().hex
        self.file = file


class RepackagedSources:
    """The routes being served, and how each one's manifest is fetched.

    @param module_for The set-up input module of a name, or None.
    @param http For tests; otherwise a client is made on first use and closed
        with the registry.
    """

    def __init__(
        self,
        module_for: Callable[[str], Optional[InputModule]],
        http: Optional[httpx.AsyncClient] = None,
    ):
        self._module_for = module_for
        self._http = http
        self._routes: OrderedDict[str, RepackagedRoute] = OrderedDict()

    def bind(self, source: TrackSource) -> RepackagedRoute:
        """Start serving a DASH source as an MP4 file.

        The file's header is built in the background from now, so it is
        likely ready by the time the renderer asks.
        """
        route = RepackagedRoute(RemuxedDash(self._loader(source), self._client()))
        self._routes[route.id] = route
        while len(self._routes) > _CAPACITY:
            _, dropped = self._routes.popitem(last=False)
            dropped.file.close()
        asyncio.ensure_future(route.file.prepare()).add_done_callback(_retrieve)
        return route

    def retire(self, route_id: str) -> None:
        """Stop serving a route; one already dropped is left alone."""
        route = self._routes.pop(route_id, None)
        if route is not None:
            route.file.close()

    def find(self, route_id: str) -> Optional[RepackagedRoute]:
        route = self._routes.get(route_id)
        if route is not None:
            self._routes.move_to_end(route_id)
        return route

    async def close(self) -> None:
        for route in self._routes.values():
            route.file.close()
        self._routes.clear()
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                follow_redirects=True, http2=True, timeout=_HTTP_TIMEOUT_S
            )
        return self._http

    def _loader(self, source: TrackSource) -> ManifestLoader:
        where = source.source
        if isinstance(where, DirectUrl):
            return lambda: self._fetch_manifest(where.url)
        if isinstance(where, ModuleAsset):
            return lambda: self._module_manifest(where)
        raise ValueError("live audio has no manifest")

    async def _fetch_manifest(self, url: str) -> tuple[bytes, str]:
        try:
            async with self._client().stream("GET", url) as response:
                if response.status_code != 200:
                    raise UpstreamUnavailable(f"HTTP {response.status_code}")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > _MAX_MANIFEST_BYTES:
                        raise UnsupportedManifest("the DASH manifest is too large")
                return bytes(data), str(response.url)
        except httpx.InvalidURL:
            raise UnsupportedManifest("the DASH manifest's URL is malformed") from None
        except httpx.HTTPError as e:
            # The type alone: the text of one names the link.
            raise UpstreamUnavailable(type(e).__name__) from None

    async def _module_manifest(self, asset: ModuleAsset) -> tuple[bytes, str]:
        module = self._module_for(asset.module)
        if module is None:
            raise SourceUnavailableError("This track's source is not available")
        info = await module.get_content_info(asset.asset_id)
        if info is None:
            raise SourceUnavailableError("This track's source no longer has it")
        return await asyncio.to_thread(_read_whole, info), ""


def _read_whole(info: ContentInfo) -> bytes:
    if info.local_path:
        with Path(info.local_path).open("rb") as file:
            return file.read(_MAX_MANIFEST_BYTES + 1)
    if info.reader is None:
        raise UnsupportedManifest("the DASH manifest cannot be read")
    reader = info.reader()
    try:
        data = bytearray()
        while len(data) <= _MAX_MANIFEST_BYTES:
            chunk = reader.read(_MAX_MANIFEST_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
        return bytes(data)
    finally:
        reader.close()


def _retrieve(task: asyncio.Future) -> None:
    """A failed background index is found again by the request that needs it."""
    if not task.cancelled():
        task.exception()


def repackaged_url(server_addr: tuple[str, int], route_id: str) -> str:
    return f"{server_base_url(server_addr)}{ROUTE_PREFIX}/{route_id}"


class _ClosingResponse(StreamingResponse):
    """Closes the body's generator on every exit. A client going away leaves
    it suspended mid-fetch otherwise, holding the upstream transfer open."""

    def __init__(self, body: AsyncIterator[bytes], *args, **kwargs) -> None:
        super().__init__(body, *args, **kwargs)
        self._body = body

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._body.aclose()


def register_repackaged_route(app: FastAPI, sources: RepackagedSources) -> None:
    @app.api_route(f"{ROUTE_PREFIX}/{{route_id}}", methods=["GET", "HEAD"])
    async def get_repackaged(route_id: str, request: Request):
        route = sources.find(route_id)
        if route is None:
            raise HTTPException(410, "Repackaged stream expired")
        file = route.file
        # A source that cannot be played is a 4xx, final to any renderer; one
        # that cannot be reached is a 5xx, which one that retries asks again.
        try:
            await asyncio.wait_for(file.prepare(), _PREPARE_TIMEOUT_S)
        except (UnsupportedManifest, UnsupportedMedia) as e:
            logger.warning("A DASH source cannot be repackaged: %s", e)
            raise HTTPException(415, str(e))
        except SourceUnavailableError as e:
            raise HTTPException(503, str(e), headers=_RETRY)
        except (UpstreamUnavailable, asyncio.TimeoutError, TimeoutError) as e:
            logger.warning("A DASH source could not be indexed: %r", e)
            raise HTTPException(503, "Media storage did not respond", headers=_RETRY)

        try:
            span = ranged_content.resolve_range(request.headers.get("range"), file.size)
        except ranged_content.UnsatisfiableRange:
            return ranged_content.unsatisfiable_response(file.size)
        if request.method == "HEAD":
            return ranged_content.head_response(span, file.size, MP4)

        start, end = span if span is not None else (0, file.size - 1)
        body = file.read(start, end)
        # Read before any header goes out, while a failure can still be told.
        try:
            first = await anext(body, b"")
        except UnsupportedManifest as e:
            raise HTTPException(415, str(e))
        except UpstreamUnavailable as e:
            logger.warning("A DASH segment could not be fetched: %r", e)
            raise HTTPException(503, "Media storage did not respond", headers=_RETRY)
        status, headers = ranged_content.range_headers(span, file.size)
        return _ClosingResponse(
            _after(first, body), status_code=status, media_type=MP4, headers=headers
        )


async def _after(first: bytes, rest: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    try:
        yield first
        async for chunk in rest:
            yield chunk
    except (UpstreamUnavailable, UnsupportedManifest) as e:
        # The length already went out; stopping short is all that is left.
        logger.warning("A DASH segment broke off mid-transfer: %r", e)
    finally:
        await rest.aclose()
