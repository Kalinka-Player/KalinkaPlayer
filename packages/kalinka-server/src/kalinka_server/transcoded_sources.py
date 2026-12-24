"""Tracks converted by the transcoder for a renderer that cannot take them.

A renderer reads such a track from the transcoder itself, on the address it
reaches this server at. The transcoder takes the track in as the source is
appended, and has the renderer wait for as long as it takes to open; its stream
is closed when the renderer's is.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Callable, Optional

from kalinka_plugin_sdk.inputmodule import (
    DirectUrl,
    InputModule,
    ModuleAsset,
    SmbUrl,
    SourceUnavailableError,
    TrackSource,
)
from kalinka_plugin_sdk.transcoder import (
    DsdToPcm,
    TranscodeOutput,
    TranscodeRefused,
    TranscoderUnavailable,
    TranscodeSource,
)

from .config_model import TranscodeRate, TranscoderConfig
from .content_urls import content_url
from .media_formats import DASH, canonical_media_type
from .netutils import server_base_url
from .stream_state import SignalPath, StreamInfo, StreamState
from .transcoder_client import OpeningStream, TranscodedStream, TranscoderClient

logger = logging.getLogger(__name__.split(".")[-1])

# To ask a module where its track lies; other commands to the renderer wait.
_LOCATE_TIMEOUT_S = 10.0
# A seek to the very end still has this much to play.
_LEFT_TO_PLAY_MS = 100


class TranscodedRoute:
    """One track on its way through the transcoder.

    @param url Where the renderer reads it.
    @param opening The stream, or what kept it from being asked for, which the
        renderer finds out at ``url`` when the track's turn comes.
    """

    def __init__(self, url: str, start_offset_ms: int, opening: OpeningStream | str):
        self.url = url
        self._start_offset_ms = start_offset_ms
        self._problem = opening if isinstance(opening, str) else None
        self._taken_in = None if isinstance(opening, str) else opening
        self._opening: Optional[asyncio.Task[Optional[TranscodedStream]]] = None
        if self._taken_in is not None:
            self._opening = asyncio.ensure_future(self._open(self._taken_in))

    async def _open(self, opening: OpeningStream) -> Optional[TranscodedStream]:
        try:
            return await opening.opened()
        except (TranscodeRefused, TranscoderUnavailable) as e:
            logger.warning("A track cannot be transcoded: %s", e)
            self._problem = str(e)
            return None

    async def opened(self) -> Optional[TranscodedStream]:
        """The stream once its source is open; None when it cannot be."""
        return None if self._opening is None else await asyncio.shield(self._opening)

    def close(self) -> None:
        opening = self._opening
        if opening is None:
            return
        if not opening.done():
            opening.cancel()
            # Cancelled before its first step, it has not closed the stream.
            opening.add_done_callback(lambda _: self.close())
        else:
            _in_background(self._taken_in.aclose())

    def seekable_position(self, position_ms: int) -> Optional[int]:
        """``position_ms``, or the nearest one a new stream can start at; None
        when the source is known to have no way to get there."""
        stream = self._stream()
        if stream is not None:
            if stream.last_start_offset_ms is None:
                return None
            position_ms = min(
                position_ms, stream.last_start_offset_ms - _LEFT_TO_PLAY_MS
            )
        return max(0, position_ms)

    def seen_from_track(self, state: StreamState) -> StreamState:
        """What the renderer says of the stream, as it is true of the track:
        the renderer knows neither where in it the stream began nor what the
        transcoder did to it."""
        stream = self._stream()
        failure = self._problem or (stream.failure if stream is not None else None)
        info = state.stream_info
        return replace(
            state,
            position=state.position + self._start_offset_ms,
            error=(
                replace(state.error, message=failure)
                if state.error is not None and failure
                else state.error
            ),
            stream_info=self._whole(info, stream) if info and stream else info,
        )

    def _whole(self, info: StreamInfo, stream: TranscodedStream) -> StreamInfo:
        length = (
            info.duration_ms if info.duration_ms is not None else stream.duration_ms
        )
        paths = [p for p in (stream.signal_path, info.signal_path) if p is not None]
        steps = [step for path in paths for step in path.steps]
        return replace(
            info,
            format=stream.source_format or info.format,
            duration_ms=None if length is None else length + self._start_offset_ms,
            signal_path=(
                SignalPath(steps, sum(path.latency_ms for path in paths))
                if steps
                else None
            ),
        )

    def _stream(self) -> Optional[TranscodedStream]:
        opening = self._opening
        if opening is None or not opening.done() or opening.cancelled():
            return None
        return opening.result()


class TranscodedSources:
    """The routes being served.

    @param settings Read at every bind, so a change holds from the next track.
    @param module_for The set-up input module of a name, or None.
    """

    def __init__(
        self,
        transcoder: TranscoderClient,
        settings: Callable[[], TranscoderConfig],
        module_for: Callable[[str], Optional[InputModule]],
    ):
        self._transcoder = transcoder
        self._settings = settings
        self._module_for = module_for
        self._routes: set[TranscodedRoute] = set()

    @property
    def available(self) -> bool:
        return self._transcoder.available

    @property
    def preferred_format(self) -> str:
        return self._settings().format.media_type

    def on_available_changed(self, callback: Callable[[], None]) -> None:
        self._transcoder.on_available_changed(callback)

    async def bind(
        self,
        source: TrackSource,
        media_type: str,
        server_addr: tuple[str, int],
        start_offset_ms: int = 0,
    ) -> TranscodedRoute:
        """Start converting ``source`` to ``media_type`` from an offset on, and
        be back once it can be read, before it is open.

        What stands in the way does not raise: the track may only be the next
        one. The renderer gets an address with nothing at it instead, and fails
        when it comes to that track.

        @param server_addr Where the renderer reaches this server, and so the
            transcoder too.
        """
        output = _output(self._settings(), media_type)
        opening: OpeningStream | str
        try:
            async with asyncio.timeout(_LOCATE_TIMEOUT_S):
                located = await self._locate(source, server_addr)
            opening = await self._transcoder.begin(
                replace(located, start_offset_ms=start_offset_ms), output
            )
            port, path = opening.port, opening.path
        except (TranscodeRefused, TranscoderUnavailable, SourceUnavailableError) as e:
            opening = str(e)
        except TimeoutError:
            opening = "This track's source did not answer"
        except Exception as e:  # noqa: BLE001 - a plugin's, and the queue plays on
            opening = f"This track's source failed ({type(e).__name__})"
        if isinstance(opening, str):
            logger.warning("A track cannot be transcoded: %s", opening)
            port, path = self._transcoder.audio_port, "/stream/none"
        url = f"{server_base_url((server_addr[0], port))}{path}"
        route = TranscodedRoute(url, start_offset_ms, opening)
        self._routes.add(route)
        return route

    def retire(self, route: TranscodedRoute) -> None:
        """Close a route's stream; one already retired is left alone."""
        if route in self._routes:
            self._routes.remove(route)
            route.close()

    async def close(self) -> None:
        for route in list(self._routes):
            self.retire(route)

    async def _locate(
        self, source: TrackSource, server_addr: tuple[str, int]
    ) -> TranscodeSource:
        """Where the transcoder reads it itself, rather than through here."""
        where = source.source
        if isinstance(where, DirectUrl):
            return TranscodeSource(where.url, source.format)
        if isinstance(where, SmbUrl):
            return TranscodeSource(where.url, source.format, account=where.account)
        if not isinstance(where, ModuleAsset):
            raise ValueError("live audio is not transcoded")
        served = TranscodeSource(
            content_url(server_addr, where.module, where.asset_id), source.format
        )
        # A manifest's segments are fetched over HTTP, so it has to be as well.
        if canonical_media_type(source.format) == DASH:
            return served
        module = self._module_for(where.module)
        if module is None:
            raise SourceUnavailableError("This track's source is not available")
        info = await module.get_content_info(where.asset_id)
        if info is None:
            raise SourceUnavailableError("This track's source no longer has it")
        if info.live is not None:
            return served
        if info.local_path:
            return replace(served, uri=f"file://{info.local_path}")
        if info.smb is not None:
            return replace(served, uri=info.smb.url, account=info.smb.account)
        return served


def _output(settings: TranscoderConfig, media_type: str) -> TranscodeOutput:
    rate = settings.sample_rate
    return TranscodeOutput(
        media_type=media_type,
        sample_rate_hz=None if rate is TranscodeRate.source else int(rate.value),
        dsd=DsdToPcm(
            pcm_rate=settings.dsd_pcm_rate.value,
            filter=settings.dsd_filter.value,
            gain=settings.dsd_gain_db.value,
        ),
    )


_background: set[asyncio.Future] = set()


def _in_background(work) -> None:
    task = asyncio.ensure_future(work)
    _background.add(task)
    task.add_done_callback(_retrieve)


def _retrieve(task: asyncio.Future) -> None:
    _background.discard(task)
    if not task.cancelled():
        task.exception()
