"""Converted tracks and original SMB files served by the transcoder.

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

from kalinka_plugin_sdk.datamodel import TranscodedFormat
from kalinka_plugin_sdk.inputmodule import (
    DirectUrl,
    InputModule,
    ModuleAsset,
    SmbUrl,
    SourceUnavailableError,
    TrackSource,
)
from kalinka_plugin_sdk.transcoder import (
    TranscodeOutput,
    TranscodeRefused,
    TranscoderUnavailable,
    TranscodeSource,
)

from .content_urls import content_url
from .media_formats import DASH, FLAC, MUSIC_PCM, OGG, WAV, canonical_media_type
from .transcoder_proto import transcoder_pb2 as pb
from .netutils import server_base_url
from .stream_state import AudioFormatInfo, SignalPath, SignalStep, StreamInfo, StreamState
from .transcoder_client import OpeningStream, TranscodedStream, TranscoderClient
from .transcoding_settings import TranscodingSettings

logger = logging.getLogger(__name__.split(".")[-1])

# To ask a module where its track lies; other commands to the renderer wait.
_LOCATE_TIMEOUT_S = 10.0
_RELAY_PROBE_TIMEOUT_S = 0.15
# A seek to the very end still has this much to play.
_LEFT_TO_PLAY_MS = 100
#: The codec in each container the transcoder makes, and whether it keeps a depth.
_CODECS = {
    MUSIC_PCM: ("pcm", True),
    FLAC: ("flac", True),
    WAV: ("pcm", True),
    OGG: ("vorbis", False),
}


def _renderer_decode(media_type: str, decoded: AudioFormatInfo) -> Optional[SignalStep]:
    codec = {FLAC: "FLAC", OGG: "Ogg Vorbis"}.get(media_type)
    if not codec:
        return None
    details = [f"{codec} to PCM"]
    if decoded.sample_rate:
        details.append(f"{decoded.sample_rate / 1000:g} kHz")
    if decoded.bits_per_sample:
        depth = f"{decoded.bits_per_sample}-bit"
        if "FLOAT" in decoded.sample_format:
            depth += " float"
        details.append(depth)
    if decoded.channels:
        channels = {1: "Mono", 2: "Stereo"}
        details.append(channels.get(decoded.channels, f"{decoded.channels} channels"))
    return SignalStep("decode", "Decoded by renderer", " · ".join(details), media_type == FLAC)


class TranscodedRoute:
    """One track on its way through the transcoder.

    @param url Where the renderer reads it.
    @param opening The stream, or what kept it from being asked for, which the
        renderer finds out at ``url`` when the track's turn comes.
    """

    def __init__(self, url: str, start_offset_ms: int, opening: OpeningStream | str):
        self.url = url
        self._start_offset_ms = start_offset_ms
        self.music = None
        self.seek_format: Optional[TranscodedFormat] = None
        self._closed = False
        self.located: Optional[TranscodeSource] = None
        self._problem = opening if isinstance(opening, str) else None
        self._taken_in = None if isinstance(opening, str) else opening
        self._opening: Optional[asyncio.Task[Optional[TranscodedStream]]] = None
        if self._taken_in is not None:
            self._opening = asyncio.ensure_future(self._open(self._taken_in))

    async def _open(self, opening: OpeningStream) -> Optional[TranscodedStream]:
        try:
            return await opening.opened()
        except (TranscodeRefused, TranscoderUnavailable) as e:
            logger.warning("The transcoder could not open a track (%s)", type(e).__name__)
            self._problem = str(e)
            return None

    @property
    def accepted(self) -> bool:
        """Whether the service allocated a reader path."""
        return self._taken_in is not None

    async def opened(self) -> Optional[TranscodedStream]:
        """The stream once its source is open; None when it cannot be."""
        return None if self._opening is None else await asyncio.shield(self._opening)

    async def failed_within(self, seconds: float) -> bool:
        """Whether it is known by then that there is no stream."""
        try:
            async with asyncio.timeout(seconds):
                return await self.opened() is None
        except TimeoutError:
            return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.music is not None:
            self.music.close()
        opening = self._opening
        if opening is None:
            return
        if not opening.done():
            opening.cancel()
            # Cancelled before its first step, it has not closed the stream.
            opening.add_done_callback(lambda _: _in_background(self._taken_in.aclose()))
        else:
            _in_background(self._taken_in.aclose())

    def sent_format(self) -> Optional[TranscodedFormat]:
        """Keep the last confirmed format while a seek opens the same conversion."""
        if self._opening is not None and not self._opening.done():
            return self.seek_format
        stream = self._stream()
        if stream is None:
            return None
        codec, keeps_depth = _CODECS.get(stream.media_type, (None, True))
        format = stream.output_format or AudioFormatInfo()
        return TranscodedFormat(
            mime_type=stream.media_type,
            audio_codec=codec,
            sample_rate=format.sample_rate,
            channels=format.channels,
            bits_per_sample=(format.bits_per_sample or None) if keeps_depth else None,
        )

    def seekable_position(self, position_ms: int) -> Optional[int]:
        """``position_ms``, or the nearest one a new stream can start at; None
        when the source is known to have no way to get there."""
        stream = self._stream()
        if self.music and (self.music.stream is not None or self.music.current.input_frame):
            limit = self.music.current.last_start_offset_ms
            if limit is None:
                return None
            target = max(0, min(position_ms, limit - _LEFT_TO_PLAY_MS))
            return target if self.music.covers_seek(target) else None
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
            position=state.position if self.music else state.position + self._start_offset_ms,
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
        duration = None if length is None else length + self._start_offset_ms
        if self.music:
            duration = self.music.current.duration
        converted, rendered = stream.signal_path, info.signal_path
        steps = list(converted.steps) if converted else []
        if steps and steps[-1].kind == "sent":
            steps[-1] = replace(steps[-1], name="Sent to renderer")
            if not rendered or not any(step.kind == "decode" for step in rendered.steps):
                if decode := _renderer_decode(stream.media_type, info.format):
                    steps.append(decode)
        if rendered:
            steps.extend(rendered.steps)
        latency = sum(path.latency_ms for path in (converted, rendered) if path)
        return replace(
            info,
            as_received=info,
            format=stream.source_format or info.format,
            duration_ms=duration,
            signal_path=SignalPath(steps, latency) if steps else None,
        )

    def _stream(self) -> Optional[TranscodedStream]:
        opening = self._opening
        if opening is None or not opening.done() or opening.cancelled():
            return None
        return opening.result()


class TranscodedSources:
    """The routes being served.

    @param settings_for Takes a renderer id. Call :meth:`settings_changed`
        after changing them.
    @param module_for The set-up input module of a name, or None.
    """

    def __init__(
        self,
        transcoder: TranscoderClient,
        settings_for: Callable[[str], TranscodingSettings],
        module_for: Callable[[str], Optional[InputModule]],
    ):
        self._transcoder = transcoder
        self.settings_for = settings_for
        self._observers: list[Callable[[], None]] = []
        self._settings_observers: list[Callable[[str], None]] = []
        self._module_for = module_for
        self._routes: set[TranscodedRoute] = set()

    @property
    def available(self) -> bool:
        return self._transcoder.available

    def on_changed(self, callback: Callable[[], None]) -> None:
        """``callback`` runs when availability or settings change."""
        self._transcoder.on_available_changed(callback)
        self._observers.append(callback)

    def on_settings_changed(
        self, callback: Callable[[str], None]
    ) -> Callable[[], None]:
        """``callback`` takes the renderer whose settings changed.

        @return Ends that. Safe to repeat.
        """
        observers = self._settings_observers
        observers.append(callback)
        return lambda: observers.remove(callback) if callback in observers else None

    def settings_changed(self, renderer_id: str) -> None:
        for observer in list(self._observers):
            observer()
        for follow in list(self._settings_observers):
            follow(renderer_id)

    async def bind(
        self,
        source: TrackSource,
        output: Optional[TranscodeOutput],
        server_addr: tuple[str, int],
        start_offset_ms: int = 0,
        playback: Optional[pb.Playback] = None,
        located: Optional[TranscodeSource] = None,
    ) -> TranscodedRoute:
        """Start a conversion, or serve the original SMB file for a null output.

        What stands in the way does not raise: the track may only be the next
        one. The renderer gets an address with nothing at it instead, and fails
        when it comes to that track.

        @param server_addr Where the renderer reaches this server, and so the
            transcoder too.
        """
        opening: OpeningStream | str
        try:
            async with asyncio.timeout(_LOCATE_TIMEOUT_S):
                located = located or await self.locate(source, server_addr)
            opening = await self._transcoder.begin(
                replace(located, start_offset_ms=start_offset_ms),
                output,
                **({"playback": playback} if playback else {}),
            )
            port, path = opening.port, opening.path
        except (TranscodeRefused, TranscoderUnavailable, SourceUnavailableError) as e:
            opening = str(e)
        except TimeoutError:
            opening = "This track's source did not answer"
        except Exception as e:  # noqa: BLE001 - a plugin's, and the queue plays on
            opening = f"This track's source failed ({type(e).__name__})"
        if isinstance(opening, str):
            logger.warning("The transcoder could not accept a track")
            port, path = self._transcoder.audio_port, "/stream/none"
        url = f"{server_base_url((server_addr[0], port))}{path}"
        if playback:
            url += f"?epoch={playback.generation}"
        route = TranscodedRoute(url, start_offset_ms, opening)
        route.located = located
        self._routes.add(route)
        return route

    async def passthrough(
        self, source: TrackSource, server_addr: tuple[str, int]
    ) -> Optional[TranscodedRoute]:
        """Bind a seekable SMB file without taking over decoding or the clock."""
        if (
            not self.available
            or source.sequential
            or not isinstance(source.source, (SmbUrl, ModuleAsset))
        ):
            return None
        try:
            async with asyncio.timeout(_RELAY_PROBE_TIMEOUT_S):
                located = await self._locate_file(source, server_addr)
        except (SourceUnavailableError, TimeoutError):
            return None
        except Exception as error:
            logger.warning("Optional SMB lookup failed (%s)", type(error).__name__)
            return None
        if not located.uri.startswith("smb://"):
            return None
        mime = canonical_media_type(source.format) or source.format
        route = await self.bind(
            source, None, server_addr, located=replace(located, mime_type=mime)
        )
        if not route.accepted and isinstance(source.source, ModuleAsset):
            self.retire(route)
            return None
        return route

    def retire(self, route: TranscodedRoute) -> None:
        """Close a route's stream; one already retired is left alone."""
        if route in self._routes:
            self._routes.remove(route)
            route.close()

    async def close(self) -> None:
        for route in list(self._routes):
            self.retire(route)

    async def locate(self, source: TrackSource, server_addr: tuple[str, int]) -> TranscodeSource:
        """Where the transcoder reads it itself, rather than through here. A
        disc's track is read from the disc, not from what its module cuts out."""
        if image := source.disc_image:
            disc = await self._locate_file(
                TrackSource(source=image.asset, format=image.format), server_addr
            )
            return replace(
                disc,
                frame_range=(image.start_frame, image.end_frame, image.sample_rate_hz),
            )
        return await self._locate_file(source, server_addr)

    async def _locate_file(
        self, source: TrackSource, server_addr: tuple[str, int]
    ) -> TranscodeSource:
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


_background: set[asyncio.Future] = set()


def _in_background(work) -> None:
    task = asyncio.ensure_future(work)
    _background.add(task)
    task.add_done_callback(_retrieve)


def _retrieve(task: asyncio.Future) -> None:
    _background.discard(task)
    if not task.cancelled():
        task.exception()
