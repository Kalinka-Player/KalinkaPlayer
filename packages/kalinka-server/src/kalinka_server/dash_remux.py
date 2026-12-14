"""A DASH presentation read as the one MP4 file it amounts to.

A renderer that plays MP4 but not DASH is given a file that does not exist:
its header is written here from the sample tables of every segment, and its
audio is the segments' own bytes, fetched from where the manifest keeps them
as the renderer asks for each range. Building the header costs one small
read of each segment, for the few kilobytes ahead of its samples; the audio
itself is never held here.

The manifest's links may be signed, and a signature runs out: a segment that
is refused is asked for again through a fresh manifest, whose segments lie as
the old ones did. No link is ever logged.
"""

from __future__ import annotations

import asyncio
import logging
from bisect import bisect_right
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable, Optional

import httpx
from kalinka_plugin_sdk.inputmodule import SourceUnavailableError

from . import dash_manifest, mp4_remux
from .dash_manifest import DashManifest, UnsupportedManifest
from .mp4_remux import AudioTrack, Fragment

logger = logging.getLogger(__name__.split(".")[-1])

#: Read ahead of a segment's samples for its tables; a fragment that needs
#: more says how much.
_HEAD_BYTES = 8 * 1024
_MAX_HEAD_BYTES = 4 * 1024 * 1024
_MAX_INIT_BYTES = 1024 * 1024
#: Segments read at once while the header is built.
_CONCURRENT_READS = 16
#: More samples than a day of audio holds; the header lists every one.
_MAX_SAMPLES = 1 << 24
#: More fragments than a segment that is a whole track divides into.
_MAX_SEGMENT_FRAGMENTS = 4096
#: What a store answers once a signed link has run out.
_EXPIRED_STATUSES = (401, 403, 404, 410)

#: Fetches the manifest: its bytes, and the URL its relative links resolve
#: against, empty when it came from nowhere a link could be relative to. A
#: SourceUnavailableError it raises is passed on with its reason; any other
#: failure is known by its type alone, since its text may name a link.
ManifestLoader = Callable[[], Awaitable[tuple[bytes, str]]]


class UpstreamUnavailable(Exception):
    """Where the segments are kept did not serve one; worth another try."""


class _LinkExpired(Exception):
    pass


@dataclass(frozen=True)
class _Extent:
    """A run of samples: where it lies in the file, and in its segment."""

    file_offset: int
    segment: int
    segment_offset: int
    size: int


class RemuxedDash:
    """One DASH presentation, served as an ordinary MP4 file.

    @param load_manifest Called for the manifest at first, and again whenever
        its links stop being honoured.
    @param http Shared with every other presentation; never closed here.
    """

    def __init__(self, load_manifest: ManifestLoader, http: httpx.AsyncClient):
        self._load_manifest = load_manifest
        self._http = http
        self._manifest: Optional[DashManifest] = None
        self._header = b""
        self._extents: tuple[_Extent, ...] = ()
        self._starts: tuple[int, ...] = ()
        # Each segment's length when it was indexed: one that answers with
        # another is no longer the segment the header describes.
        self._segment_sizes: tuple[int, ...] = ()
        self._size = 0
        self._preparing: Optional[asyncio.Task] = None
        self._refreshing = asyncio.Lock()
        # Bumped by each fresh manifest, so links that ran out together are
        # replaced once.
        self._links = 0

    async def prepare(self) -> None:
        """Read the manifest and every segment's tables, once.

        Safe to await from several requests at once, and again after a
        failure, which starts over.

        @raise dash_manifest.UnsupportedManifest, mp4_remux.UnsupportedMedia
            If the presentation is not one a renderer plays.
        @raise SourceUnavailableError If whoever keeps the manifest says why
            it cannot be had.
        @raise UpstreamUnavailable If the manifest or a segment could not be
            read.
        """
        if self._preparing is None or (
            self._preparing.done()
            and (self._preparing.cancelled() or self._preparing.exception())
        ):
            self._preparing = asyncio.ensure_future(self._prepare())
        await asyncio.shield(self._preparing)

    def close(self) -> None:
        if self._preparing is not None:
            self._preparing.cancel()

    @property
    def size(self) -> int:
        """The file's length; zero until :meth:`prepare` has returned."""
        return self._size

    async def read(self, start: int, end: int) -> AsyncIterator[bytes]:
        """The file's bytes from ``start`` through ``end``, in pieces.

        @raise UpstreamUnavailable If a segment could not be fetched; bytes
            may have gone out before it.
        """
        if start < len(self._header):
            yield self._header[start : end + 1]
        at = max(start, len(self._header))
        index = max(bisect_right(self._starts, at) - 1, 0)
        while at <= end and index < len(self._extents):
            extent = self._extents[index]
            skip = at - extent.file_offset
            length = min(end + 1 - at, extent.size - skip)
            async for chunk in self._segment_bytes(
                extent.segment, extent.segment_offset + skip, length
            ):
                yield chunk
            at += length
            index += 1

    async def _prepare(self) -> None:
        manifest = await self._read_manifest()
        self._manifest = manifest
        init, _ = await self._fetch(manifest.initialization, 0, _MAX_INIT_BYTES)
        track = mp4_remux.read_audio_track(init)
        gate = asyncio.Semaphore(_CONCURRENT_READS)
        samples = 0

        def count(more: int) -> None:
            nonlocal samples
            samples += more
            if samples > _MAX_SAMPLES:
                raise mp4_remux.UnsupportedMedia("the presentation is too long")

        async def indexed(url: str) -> tuple[list[Fragment], int]:
            async with gate:
                return await self._fragments(url, track, count)

        reads = [
            asyncio.ensure_future(indexed(segment.url)) for segment in manifest.segments
        ]
        try:
            segments = await asyncio.gather(*reads)
        except BaseException:
            # The rest would read on for a file nobody is waiting for.
            for read in reads:
                read.cancel()
            raise
        per_segment = [fragments for fragments, _ in segments]
        self._segment_sizes = tuple(size for _, size in segments)
        self._header = mp4_remux.progressive_header(
            track, [fragment for fragments in per_segment for fragment in fragments]
        )
        extents = []
        at = len(self._header)
        for segment, fragments in enumerate(per_segment):
            for fragment in fragments:
                if not fragment.payload_size:
                    continue
                extents.append(
                    _Extent(at, segment, fragment.payload_offset, fragment.payload_size)
                )
                at += fragment.payload_size
        self._extents = tuple(extents)
        self._starts = tuple(extent.file_offset for extent in extents)
        self._size = at
        logger.info(
            "Indexed a DASH presentation: %d segments, %s, %d bytes as MP4",
            len(manifest.segments),
            manifest.codec,
            at,
        )

    async def _read_manifest(self) -> DashManifest:
        try:
            data, base_url = await self._load_manifest()
        except (SourceUnavailableError, UnsupportedManifest, UpstreamUnavailable):
            raise
        except Exception as e:
            # Whoever keeps the manifest words its own failures, and the text
            # of one may name a link: the type is all that is safe to pass on.
            raise UpstreamUnavailable(type(e).__name__) from None
        return dash_manifest.parse(data, base_url)

    async def _fragments(
        self, url: str, track: AudioTrack, count: Callable[[int], None]
    ) -> tuple[list[Fragment], int]:
        """Every fragment of one segment, from as little of it as says so,
        and the segment's length.

        @param count Told how many samples each fragment holds as it is read;
            raises once the presentation holds too many.
        """
        fragments: list[Fragment] = []
        at, want = 0, _HEAD_BYTES
        while True:
            data, total = await self._fetch(url, at, want)
            try:
                fragment = mp4_remux.read_fragment(data, at, track)
            except mp4_remux.Truncated as short:
                # Only ever for more than the last time, so it comes to an end.
                if at + len(data) < total and want < short.needed <= _MAX_HEAD_BYTES:
                    want = short.needed
                    continue
                if fragments:
                    # Whatever trails the last fragment holds no samples.
                    return fragments, total
                raise mp4_remux.UnsupportedMedia(
                    "a segment holds no fragment"
                ) from None
            fragments.append(fragment)
            count(len(fragment.sample_sizes))
            if fragment.end is None or fragment.end >= total:
                return fragments, total
            if len(fragments) == _MAX_SEGMENT_FRAGMENTS:
                raise mp4_remux.UnsupportedMedia("a segment holds too many fragments")
            at, want = fragment.end, _HEAD_BYTES

    async def _fetch(self, url: str, start: int, length: int) -> tuple[bytes, int]:
        """``length`` bytes of a resource from ``start``, or as many as it
        has from there, and its size. A store's passing failure is given one
        more try."""
        try:
            try:
                return await self._fetch_once(url, start, length)
            except UpstreamUnavailable:
                return await self._fetch_once(url, start, length)
        except _LinkExpired:
            raise UpstreamUnavailable("a media link was refused") from None

    async def _fetch_once(self, url: str, start: int, length: int) -> tuple[bytes, int]:
        try:
            async with self._request(url, start, length) as response:
                total = _total_size(response)
                skip = start if response.status_code == 200 else 0
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) >= skip + length:
                        break
                wanted = bytes(data[skip : skip + length])
                if len(wanted) < min(length, total - start):
                    raise UpstreamUnavailable(
                        "a media store sent less than was asked for"
                    )
                return wanted, total
        except httpx.HTTPError as e:
            # The type alone: the text of one names the link.
            raise UpstreamUnavailable(type(e).__name__) from None

    def _request(self, url: str, start: int, length: int):
        return _checked(
            self._http.stream(
                "GET", url, headers={"Range": f"bytes={start}-{start + length - 1}"}
            )
        )

    async def _segment_bytes(
        self, segment: int, start: int, length: int
    ) -> AsyncIterator[bytes]:
        """``length`` bytes of a segment from ``start``. A link that ran out
        is replaced once, and a transfer that broke off is taken up once where
        it stopped; the one does not use up the other."""
        sent = 0
        resumed = refreshed = False
        while sent < length:
            links = self._links
            try:
                async with self._request(
                    self._manifest.segments[segment].url, start + sent, length - sent
                ) as response:
                    if response.status_code != 206:
                        raise UpstreamUnavailable("a media store does not serve ranges")
                    if _total_size(response) != self._segment_sizes[segment]:
                        raise UpstreamUnavailable("a segment is not the one indexed")
                    async for chunk in response.aiter_bytes():
                        chunk = chunk[: length - sent]
                        sent += len(chunk)
                        yield chunk
                if sent < length:
                    raise UpstreamUnavailable("a segment ended early")
            except _LinkExpired:
                if refreshed:
                    raise UpstreamUnavailable("a media link was refused") from None
                refreshed = True
                await self._refresh_links(links)
            except (httpx.HTTPError, UpstreamUnavailable) as e:
                if resumed:
                    if isinstance(e, UpstreamUnavailable):
                        raise
                    # The type alone: the text of one names the link.
                    raise UpstreamUnavailable(type(e).__name__) from None
                resumed = True

    async def _refresh_links(self, seen: int) -> None:
        async with self._refreshing:
            if self._links != seen:
                return
            try:
                fresh = await self._read_manifest()
            except (SourceUnavailableError, UnsupportedManifest) as e:
                # Mid-transfer there is nobody left to tell the reason to.
                raise UpstreamUnavailable(type(e).__name__) from None
            if not _same_layout(fresh, self._manifest):
                raise UpstreamUnavailable("the presentation changed under its links")
            self._manifest = fresh
            self._links += 1
            logger.info("Took fresh links for a DASH presentation")


class _checked:
    """An httpx stream whose refusal is told apart from its failure."""

    def __init__(self, stream):
        self._stream = stream

    async def __aenter__(self) -> httpx.Response:
        try:
            response = await self._stream.__aenter__()
        except httpx.InvalidURL:
            raise UnsupportedManifest("a DASH media URL is malformed") from None
        if response.status_code in (200, 206):
            return response
        await self._stream.__aexit__(None, None, None)
        if response.status_code in _EXPIRED_STATUSES:
            raise _LinkExpired()
        raise UpstreamUnavailable(f"HTTP {response.status_code}")

    async def __aexit__(self, *exc_info):
        return await self._stream.__aexit__(*exc_info)


def _same_layout(fresh: DashManifest, indexed: DashManifest) -> bool:
    """Whether fresh links lead to the audio the header was written for, as
    far as a manifest tells: another quality has another rate or timeline."""
    return (
        fresh.codec == indexed.codec
        and fresh.timescale == indexed.timescale
        and [segment.duration for segment in fresh.segments]
        == [segment.duration for segment in indexed.segments]
    )


def _total_size(response: httpx.Response) -> int:
    """How long the resource is, as the answer to a range request says."""
    if response.status_code == 206:
        total = response.headers.get("Content-Range", "").rpartition("/")[2]
    else:
        total = response.headers.get("Content-Length", "")
    if not total.isdecimal():
        raise UpstreamUnavailable("a media store did not say how long a segment is")
    return int(total)
