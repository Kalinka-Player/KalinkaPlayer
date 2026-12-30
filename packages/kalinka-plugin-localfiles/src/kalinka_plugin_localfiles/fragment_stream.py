"""A seekable loopback source for one fragment of a file only the plugin can read."""

import asyncio
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from aiohttp import web

from .storage import FileStorage

_BLOCK_BYTES = 256 * 1024


@asynccontextmanager
async def fragment_stream(storage: FileStorage, path: str) -> AsyncIterator[str]:
    """Keep the NAS login and its encryption policy inside the storage reader."""
    size = storage.readers.size_of(path)
    measured = size is None
    if size is None:
        info = await asyncio.to_thread(storage.stat, path)
        if info.is_dir or not info.size:
            raise OSError("The audio file is empty or is a directory")
        size = info.size

    def read(start: int, count: int) -> bytes:
        with storage.readers.lend(path, size, measured=measured) as reader:
            reader.seek(start)
            return reader.read(count)

    denied = False

    async def serve(request: web.Request) -> web.StreamResponse:
        nonlocal denied
        if denied:
            raise web.HTTPForbidden()
        ranges = request.headers.getall("Range", [])
        try:
            start, end, _ = request.http_range.indices(size)
        except ValueError:
            start = end = 0
        # aiohttp normalises a zero-length suffix into the entire file.
        zero_suffix = ranges and re.fullmatch(r"bytes=-0+", ranges[0])
        if len(ranges) > 1 or start >= end or zero_suffix:
            raise web.HTTPRequestRangeNotSatisfiable(
                headers={"Content-Range": f"bytes */{size}"}
            )
        partial = bool(ranges)
        response = web.StreamResponse(status=206 if partial else 200)
        response.content_length = end - start
        response.headers["Accept-Ranges"] = "bytes"
        if partial:
            response.headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        if request.method == "HEAD":
            return response
        while start < end:
            try:
                count = min(end - start, _BLOCK_BYTES)
                block = await asyncio.to_thread(read, start, count)
            except OSError as error:
                denied = denied or isinstance(error, PermissionError)
                block = b""
            if not block:
                if not response.prepared:
                    if denied:
                        raise web.HTTPForbidden()
                    raise web.HTTPServiceUnavailable()
                response.force_close()
                break
            try:
                if not response.prepared:
                    await response.prepare(request)
                await response.write(block)
            except ConnectionError:
                # A seek can abandon an in-flight range.
                response.force_close()
                break
            start += len(block)
        return response

    route = "/" + secrets.token_urlsafe(24)
    app = web.Application()
    app.router.add_get(route, serve)
    runner = web.AppRunner(
        app, access_log=None, handler_cancellation=True, shutdown_timeout=0.25
    )
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        yield f"http://127.0.0.1:{runner.addresses[0][1]}{route}"
    except Exception:
        # The transcoder cannot distinguish a refused login from a broken stream.
        if denied:
            raise PermissionError("Storage refused the read") from None
        raise
    finally:
        await runner.cleanup()
