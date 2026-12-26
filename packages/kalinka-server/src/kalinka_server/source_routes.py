"""How each source reaches the renderer that is to play it.

``source_delivery`` judges what a renderer can take; here that is carried out:
an address is found or a route bound for the source, and what was bound is kept
with the :class:`Delivery` until it is released.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

from kalinka_plugin_sdk.inputmodule import DirectUrl, DiscImage, SmbUrl, TrackSource
from kalinka_plugin_sdk.transcoder import TranscodeOutput

from .content_urls import content_url
from .media_formats import DSD, FLAC, MUSIC_PCM, WAV, canonical_media_type
from .music_run import Item, MusicRun
from .live_audio import LiveAudioRegistry, LiveRoute, route_url
from .renderer_registry import RendererRecord, RendererRegistry, RendererUnavailable
from .repackaged_sources import RepackagedSources, repackaged_url
from .source_delivery import (
    converts_alike,
    playable_image,
    repackaged_format,
    transcode_output,
    unplayable_reason,
)
from .transcoded_sources import TranscodedRoute, TranscodedSources
from .transcoding_settings import TranscodeMode

# Other commands to the renderer wait meanwhile.
_OPEN_WAIT_S = 5.0


@dataclass(eq=False)
class Delivery:
    """What a renderer is told to fetch, and from where in it to play."""

    uri: str = field(repr=False)
    mime_type: str
    start_offset_ms: int = 0
    #: The disc fetched for the track, when the renderer took that option.
    image: Optional[DiscImage] = None
    #: What it was made of, and the conversion its renderer's settings called
    #: for, carried out or not. None for a live source.
    source: Optional[TrackSource] = field(default=None, repr=False)
    wanted: Optional[TranscodeOutput] = None
    #: Where in the track it was asked to start.
    begun_at_ms: int = 0
    #: The route behind ``uri``, where its owner has more to do with it; None
    #: again once released.
    live: Optional[LiveRoute] = None
    transcoded: Optional[TranscodedRoute] = None
    passthrough: Optional[TranscodedRoute] = None
    on_release: Optional[Callable[[], None]] = None
    on_activate: Optional[Callable[[], None]] = None

    async def ready(self) -> bool:
        """Wait for a staged reader without displacing a working stream on failure."""
        if self.wanted and not self.transcoded:
            return False
        reader = self.transcoded or self.passthrough
        return reader is None or await reader.opened() is not None

    def activate(self) -> None:
        """Start requesting successors once the queue owns this occurrence."""
        start, self.on_activate = self.on_activate, None
        if start:
            start()

    def release(self) -> None:
        """Stop serving what was bound for it. Safe to repeat."""
        on_release, self.on_release = self.on_release, None
        self.live = self.transcoded = self.passthrough = self.on_activate = None
        if on_release is not None:
            on_release()


class SourceRoutes:
    """Delivers sources to renderers.

    Without ``repackaged`` and ``transcoded`` every source goes out in the
    container it came in, and without ``live_audio`` no live one goes out.
    """

    def __init__(
        self,
        registry: RendererRegistry,
        live_audio: Optional[LiveAudioRegistry] = None,
        repackaged: Optional[RepackagedSources] = None,
        transcoded: Optional[TranscodedSources] = None,
    ):
        self._registry = registry
        self._live_audio = live_audio
        self._repackaged = repackaged
        self._transcoded = transcoded
        self.successor = None
        self.changed = None

    def unplayable_reason(
        self, source: TrackSource, renderer_id: Optional[str]
    ) -> Optional[str]:
        """Why ``source`` cannot be delivered so that the renderer plays it,
        fit for the user; None when it can, or when the renderer is unknown."""
        record = self._registry.get(renderer_id) if renderer_id else None
        if (
            record is None
            or self._repackaged_format(source, record)
            or self._transcode_output(source, record)
        ):
            return None
        service = self._transcoded
        available = bool(record.server_addr and service and service.available)
        reason = unplayable_reason(source, record, smb_available=available)
        if (
            reason
            and canonical_media_type(source.format) == DSD
            and available
            and record.capabilities
            and not record.capabilities.direct
            and service.settings_for(renderer_id).mode is TranscodeMode.disabled
        ):
            return f"{reason}. In Audio conversion, set Convert tracks to Automatic to play DSD as PCM."
        return reason

    def delivers_live(self, renderer_id: str) -> bool:
        record = self._registry.get(renderer_id)
        return (
            self._live_audio is not None
            and record is not None
            and bool(record.server_addr)
            and record.capabilities is not None
            and record.capabilities.output.live_pcm >= 1
        )

    def deliver_live(
        self, source: TrackSource, renderer_id: str, start_offset_ms: int = 0
    ) -> Delivery:
        """@note Only to a renderer that :meth:`delivers_live` is true of."""
        live_audio = self._live_audio
        route = live_audio.bind(source.source, source.live_policy)
        return Delivery(
            route_url(self._registry.get(renderer_id).server_addr, route),
            source.format or "",
            start_offset_ms,
            live=route,
            on_release=lambda: live_audio.retire(route),
        )

    async def deliver(
        self,
        source: TrackSource,
        renderer_id: str,
        start_offset_ms: int = 0,
        stream_id: Optional[int] = None,
        run: Optional[MusicRun] = None,
        *,
        staged: bool = False,
    ) -> Delivery:
        """The source in its own container, unless the renderer needs it in
        another or its settings have every track transcoded.

        Raises :class:`RendererUnavailable` when there is no address to give.
        """
        record = self._registry.get(renderer_id)
        wanted = self._transcode_output(
            source, record, continuing_pcm=bool(run and run.current.input_frame)
        )
        if (
            wanted
            and self.successor
            and stream_id is not None
            and record
            and record.capabilities
            and record.capabilities.supports_continuous(wanted.media_type)
        ):
            if run is None:
                run = MusicRun(Item(stream_id, source), start_offset_ms, stream_id + 1, stream_id)
        else:
            run = None
        delivery = await self._deliver(source, wanted, record, start_offset_ms, run)
        delivery.source, delivery.wanted = source, wanted
        delivery.begun_at_ms = start_offset_ms
        if not staged:
            delivery.activate()
        return delivery

    def outdated(self, delivery: Delivery, renderer_id: str) -> bool:
        """Whether the renderer's settings now call for another conversion."""
        source = delivery.source
        if source is None:
            return False
        run = delivery.transcoded.music if delivery.transcoded else None
        wanted = self._transcode_output(
            source, self._registry.get(renderer_id), continuing_pcm=bool(run and run.current.input_frame)
        )
        return not converts_alike(source, wanted, delivery.wanted)

    async def _deliver(
        self,
        source: TrackSource,
        output: Optional[TranscodeOutput],
        record: Optional[RendererRecord],
        start_offset_ms: int,
        run: Optional[MusicRun],
    ) -> Delivery:
        if record is None or record.server_addr is None:
            return Delivery(
                _own_address(source, record), source.format or "", start_offset_ms
            )
        if output:
            delivery = await self._deliver_transcoded(source, output, record, start_offset_ms, run)
            if delivery is not None:
                return delivery
        image = playable_image(source, record)
        if not image and (container := self._repackaged_format(source, record)):
            repackaged = self._repackaged
            # By id alone: the registry drops a route nobody retired, and all
            # that it kept of the track goes with it.
            route_id = repackaged.bind(source).id
            return Delivery(
                repackaged_url(record.server_addr, route_id),
                container,
                start_offset_ms,
                on_release=lambda: repackaged.retire(route_id),
            )
        direct = TrackSource(source=image.asset, format=image.format) if image else source
        if self._transcoded:
            route = await self._transcoded.passthrough(direct, record.server_addr)
            if route:
                return Delivery(
                    route.url,
                    direct.format,
                    start_offset_ms,
                    image,
                    passthrough=route,
                    on_release=lambda: self._transcoded.retire(route),
                )
        return Delivery(
            _own_address(direct, record), direct.format or "", start_offset_ms, image
        )

    async def _deliver_transcoded(
        self,
        source: TrackSource,
        output: TranscodeOutput,
        record: RendererRecord,
        start_offset_ms: int,
        run: Optional[MusicRun],
    ) -> Optional[Delivery]:
        """None when it failed and the renderer can play the source without."""
        transcoded = self._transcoded
        transport = (
            replace(output, media_type=MUSIC_PCM) if run and output.media_type == WAV else output
        )
        capabilities = record.capabilities
        if (
            run
            and record.kind == "native"
            and capabilities
            and not capabilities.direct
        ):
            run.descriptor.history_by_rate.update(dict(capabilities.music_history_by_rate))
        route = await transcoded.bind(
            source,
            transport,
            record.server_addr,
            start_offset_ms,
            playback=run.descriptor if run else None,
            located=run.current.located if run else None,
        )
        playable = (
            unplayable_reason(source, record) is None
            or self._repackaged_format(source, record) is not None
        )
        if playable and (not run or run.current.located is None):
            try:
                failed = await route.failed_within(_OPEN_WAIT_S)
            except asyncio.CancelledError:
                transcoded.retire(route)
                raise
            if failed:
                transcoded.retire(route)
                return None
        if run:

            async def following(previous):
                item = await self.successor(previous)
                if not item:
                    return None
                wanted = self._transcode_output(
                    item.source,
                    self._registry.get(record.renderer_id),
                    continuing_pcm=canonical_media_type(previous.source.format) in (FLAC, WAV),
                )
                if wanted != output or (
                    previous.source.sample_rate
                    and item.source.sample_rate
                    and previous.source.sample_rate != item.source.sample_rate
                ):
                    return None
                item.located = await transcoded.locate(item.source, record.server_addr)
                return item

            route.music = run
        delivery = Delivery(
            route.url,
            transport.media_type,
            transcoded=route,
            on_release=lambda: transcoded.retire(route),
        )
        if run:
            delivery.on_activate = lambda: run.start(route, following, lambda: self.changed(run))
        return delivery

    def _repackaged_format(
        self, source: TrackSource, record: RendererRecord
    ) -> Optional[str]:
        if self._repackaged is None or record.server_addr is None:
            return None
        return repackaged_format(source, record)

    def _transcode_output(
        self,
        source: TrackSource,
        record: Optional[RendererRecord],
        *,
        continuing_pcm: bool = False,
    ) -> Optional[TranscodeOutput]:
        if (
            record is None
            or self._transcoded is None
            or not self._transcoded.available
            or record.server_addr is None
        ):
            return None
        return transcode_output(
            source, record, self._transcoded.settings_for(record.renderer_id),
            continuing_pcm=continuing_pcm,
        )


def _own_address(source: TrackSource, record: Optional[RendererRecord]) -> str:
    """Where the source is as it came.

    A ModuleAsset is served by us, so it is addressed at the very address the
    renderer dialed to register: the one address it is known to reach. A
    DirectUrl is the module's own and goes out untouched.
    """
    where = source.source
    if isinstance(where, DirectUrl):
        return where.url
    if isinstance(where, SmbUrl):
        raise RendererUnavailable("A network share plays only through the transcoder")
    if record is None or record.server_addr is None:
        raise RendererUnavailable(
            "the renderer has no server address to serve content on"
        )
    return content_url(record.server_addr, where.module, where.asset_id)
