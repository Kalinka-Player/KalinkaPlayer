"""How each source reaches the renderer that is to play it.

``source_delivery`` judges what a renderer can take; here that is carried out:
an address is found or a route bound for the source, and what was bound is kept
with the :class:`Delivery` until it is released.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Callable, Optional

from kalinka_plugin_sdk.inputmodule import DirectUrl, DiscImage, SmbUrl, TrackSource
from kalinka_plugin_sdk.transcoder import TranscodeOutput

from .content_urls import content_url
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

# Other commands to the renderer wait meanwhile.
_OPEN_WAIT_S = 5.0


@dataclass(eq=False)
class Delivery:
    """What a renderer is told to fetch, and from where in it to play."""

    uri: str
    mime_type: str
    start_offset_ms: int = 0
    #: The disc fetched for the track, when the renderer took that option.
    image: Optional[DiscImage] = None
    #: What it was made of, and the conversion its renderer's settings called
    #: for, carried out or not. None for a live source.
    source: Optional[TrackSource] = None
    wanted: Optional[TranscodeOutput] = None
    #: Where in the track it was asked to start.
    begun_at_ms: int = 0
    #: The route behind ``uri``, where its owner has more to do with it; None
    #: again once released.
    live: Optional[LiveRoute] = None
    transcoded: Optional[TranscodedRoute] = None
    on_release: Optional[Callable[[], None]] = None

    def release(self) -> None:
        """Stop serving what was bound for it. Safe to repeat."""
        on_release, self.on_release = self.on_release, None
        self.live = self.transcoded = None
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

    def unplayable_reason(
        self, source: TrackSource, renderer_id: Optional[str]
    ) -> Optional[str]:
        """Why ``source`` cannot be delivered so that the renderer plays it,
        fit for the user; None when it can, or when the renderer is unknown."""
        record = self._registry.get(renderer_id) if renderer_id else None
        if (
            record is None
            or self._repackaged_format(source, record)
            or self._transcode_output(source, renderer_id, record)
        ):
            return None
        return unplayable_reason(source, record)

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
        self, source: TrackSource, renderer_id: str, start_offset_ms: int = 0
    ) -> Delivery:
        """The source in its own container, unless the renderer needs it in
        another or its settings have every track transcoded.

        Raises :class:`RendererUnavailable` when there is no address to give.
        """
        wanted = self._conversion_for(source, renderer_id)
        delivery = await self._deliver(source, wanted, renderer_id, start_offset_ms)
        delivery.source, delivery.wanted = source, wanted
        delivery.begun_at_ms = start_offset_ms
        return delivery

    def outdated(self, delivery: Delivery, renderer_id: str) -> bool:
        """Whether the renderer's settings now call for another conversion."""
        source = delivery.source
        return source is not None and not converts_alike(
            source, self._conversion_for(source, renderer_id), delivery.wanted
        )

    def _conversion_for(
        self, source: TrackSource, renderer_id: str
    ) -> Optional[TranscodeOutput]:
        record = self._registry.get(renderer_id)
        return self._transcode_output(source, renderer_id, record) if record else None

    async def _deliver(
        self,
        source: TrackSource,
        output: Optional[TranscodeOutput],
        renderer_id: str,
        start_offset_ms: int,
    ) -> Delivery:
        record = self._registry.get(renderer_id)
        if record is None or record.server_addr is None:
            return Delivery(
                _own_address(source, record), source.format or "", start_offset_ms
            )
        if output:
            delivery = await self._deliver_transcoded(
                source, output, record, start_offset_ms
            )
            if delivery is not None:
                return delivery
        if image := playable_image(source, record):
            return Delivery(
                content_url(
                    record.server_addr, image.asset.module, image.asset.asset_id
                ),
                image.format,
                start_offset_ms,
                image,
            )
        if container := self._repackaged_format(source, record):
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
        return Delivery(
            _own_address(source, record), source.format or "", start_offset_ms
        )

    async def _deliver_transcoded(
        self,
        source: TrackSource,
        output: TranscodeOutput,
        record: RendererRecord,
        start_offset_ms: int,
    ) -> Optional[Delivery]:
        """None when it failed and the renderer can play the source without."""
        transcoded = self._transcoded
        route = await transcoded.bind(
            source, output, record.server_addr, start_offset_ms
        )
        playable = (
            unplayable_reason(source, record) is None
            or self._repackaged_format(source, record) is not None
        )
        if playable:
            try:
                failed = await route.failed_within(_OPEN_WAIT_S)
            except asyncio.CancelledError:
                transcoded.retire(route)
                raise
            if failed:
                transcoded.retire(route)
                return None
        # The stream itself starts at the offset.
        return Delivery(
            route.url,
            output.media_type,
            transcoded=route,
            on_release=lambda: transcoded.retire(route),
        )

    def _repackaged_format(
        self, source: TrackSource, record: RendererRecord
    ) -> Optional[str]:
        if self._repackaged is None or record.server_addr is None:
            return None
        return repackaged_format(source, record)

    def _transcode_output(
        self, source: TrackSource, renderer_id: str, record: RendererRecord
    ) -> Optional[TranscodeOutput]:
        if (
            self._transcoded is None
            or not self._transcoded.available
            or record.server_addr is None
        ):
            return None
        return transcode_output(
            source, record, self._transcoded.settings_for(renderer_id)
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
