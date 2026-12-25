"""Keep DSD sounding as an output was set to, now that the Core converts it.

Renderers used to convert all DSD themselves, so that is where the rate, filter
and level were chosen. A renderer that leaves the conversion to the Core still
has them. They become the Core's settings for that renderer, once: from then on
the Core's are the ones people see and change.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Awaitable, Callable, Optional

from .renderer_prefs import RendererPreferences
from .renderer_registry import RendererRegistry, RendererUnavailable
from .tasks import detach
from .transcoding_settings import DSD_SETTINGS, TranscodingSettings

logger = logging.getLogger(__name__.split(".")[-1])


def renderer_path(name: str) -> str:
    """The renderer's own setting for one of :data:`DSD_SETTINGS`."""
    return f"output.{name}"


class DsdSettingsCarryOver:
    """Copies the settings of a renderer that connects, unless it has before.

    @param read The renderer's own settings page.
    @param on_changed Takes the renderer id once its Core settings changed.
    """

    def __init__(
        self,
        registry: RendererRegistry,
        prefs: RendererPreferences,
        read: Callable[[str], Awaitable[dict]],
        on_changed: Callable[[str], None],
    ):
        self._registry = registry
        self._prefs = prefs
        self._read = read
        self._on_changed = on_changed

    def ready(self, renderer_id: str, after: Optional[asyncio.Task] = None) -> None:
        """The renderer can answer settings requests.

        @param after Work that may still change its settings, waited for.
        """
        record = self._registry.get(renderer_id)
        if (
            record is not None
            and record.leaves_dsd
            and not self._prefs.dsd_carried_over(renderer_id)
        ):
            detach(self._carry_over(renderer_id, after))

    async def _carry_over(
        self, renderer_id: str, after: Optional[asyncio.Task]
    ) -> None:
        if after is not None:
            await asyncio.wait([after])
        try:
            page = await self._read(renderer_id)
        except (RendererUnavailable, asyncio.TimeoutError) as exc:
            logger.warning(
                "DSD settings of renderer %s not read, will retry when it "
                "reconnects: %s",
                renderer_id,
                exc or "the renderer did not answer",
            )
            return
        values = {
            field["path"]: field.get("value")
            for section in page.get("sections", [])
            for field in section.get("fields", [])
        }
        theirs = TranscodingSettings.from_saved(
            {name: values.get(renderer_path(name)) for name in DSD_SETTINGS}
        )
        defaults = TranscodingSettings()
        # Checked again: it may have reconnected while the first answer came.
        if theirs == defaults or self._prefs.dsd_carried_over(renderer_id):
            return
        ours = self._prefs.transcoding(renderer_id)
        changed = ours.dsd == defaults.dsd
        if changed:
            logger.info(
                "Renderer %s keeps its DSD conversion settings: %s",
                renderer_id,
                theirs.to_saved(),
            )
            ours = replace(ours, **theirs.dsd)
        self._prefs.carry_over_dsd(renderer_id, ours)
        if changed:
            self._on_changed(renderer_id)
