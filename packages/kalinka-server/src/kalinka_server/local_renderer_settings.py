"""Bring the local renderer's settings back after a reinstall.

The renderer keeps its settings in a state directory that belongs to its own
account, out of the backup's reach. So the Core keeps a copy of them in
renderers.json, which a full backup includes, and gives that copy to a renderer
on this machine whose id is not the one the copy came from: the renderer a
reflash or a reinstall put in place of the old one. A renderer still carrying
the id of the copy keeps what it has, and an older backup, without a copy,
leaves the renderer as it is.

Only a native renderer on this machine is read or written; renderers elsewhere
are never touched. Volume control is never restored: the restored box may be
wired to a different amplifier or to speakers alone, and a setting meant for an
amp that controls the volume would play them at full scale.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Mapping

from .renderer_core_settings import DEVICE_MODULE_PATH
from .renderer_prefs import RendererPreferences, RendererSettingsCopy
from .renderer_registry import RendererRegistry, RendererUnavailable

logger = logging.getLogger(__name__.split(".")[-1])

NEVER_RESTORED = frozenset(
    {
        "output.volume_mode",
        "output.session_start_volume_ceiling_percent",
        DEVICE_MODULE_PATH,
    }
)

ReadSettings = Callable[[str], Awaitable[dict]]
WriteSettings = Callable[[str, Mapping[str, str]], Awaitable[dict]]


def restorable(snapshot: dict) -> tuple[tuple[str, str], ...]:
    """The settings someone changed from their default and could set again."""
    return tuple(
        (field["path"], field["value"])
        for section in snapshot.get("sections", [])
        for field in section.get("fields", [])
        if field["path"] not in NEVER_RESTORED
        and not field.get("read_only")
        and field.get("type") != "trigger"
        and isinstance(field.get("value"), str)
        and field["value"] != field.get("default")
    )


class LocalRendererSettings:
    """Keeps the copy current and restores it to a replacement renderer.

    ``read`` and ``write`` are the renderer's settings page as clients see it,
    Core-owned paths included, so a restore goes through the same validation
    as a person changing those settings by hand.

    Work runs in background tasks, one at a time, so neither the renderer's
    handshake nor a settings request waits for it.
    """

    def __init__(
        self,
        registry: RendererRegistry,
        prefs: RendererPreferences,
        read: ReadSettings,
        write: WriteSettings,
    ):
        self._registry = registry
        self._prefs = prefs
        self._read = read
        self._write = write
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    def ready(self, renderer_id: str) -> None:
        """The renderer has been welcomed and can answer settings requests."""
        self._spawn(renderer_id, self._reconcile)

    def changed(self, renderer_id: str) -> None:
        """The renderer's settings were changed through this Core."""
        self._spawn(renderer_id, self._copy)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _connected_here(self, renderer_id: str) -> bool:
        record = self._registry.get(renderer_id)
        return (
            record is not None
            and record.session is not None
            and record.local
            and record.compatible
            and record.kind == "native"
        )

    def _spawn(self, renderer_id: str, work: Callable[[str], Awaitable[None]]) -> None:
        if not self._connected_here(renderer_id):
            return
        task = asyncio.create_task(self._serialised(renderer_id, work))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _serialised(
        self, renderer_id: str, work: Callable[[str], Awaitable[None]]
    ) -> None:
        async with self._lock:
            try:
                await work(renderer_id)
            except (RendererUnavailable, asyncio.TimeoutError) as exc:
                logger.warning(
                    "Local renderer %s settings not synced: %s",
                    renderer_id,
                    exc or "the renderer did not answer",
                )
            except Exception:
                logger.exception("Local renderer %s settings not synced", renderer_id)

    async def _reconcile(self, renderer_id: str) -> None:
        saved = self._prefs.local_renderer
        if (
            saved is not None
            and saved.renderer_id != renderer_id
            and not self._connected_here(saved.renderer_id)
        ):
            await self._restore(renderer_id, saved)
        await self._copy(renderer_id)

    async def _restore(self, renderer_id: str, saved: RendererSettingsCopy) -> None:
        changes = {
            path: value for path, value in saved.settings if path not in NEVER_RESTORED
        }
        logger.info(
            "Restoring %d settings of local renderer %s to its replacement %s",
            len(changes),
            saved.renderer_id,
            renderer_id,
        )
        if changes:
            result = await self._write(renderer_id, changes)
            for outcome in result["outcomes"]:
                if not outcome["applied"]:
                    logger.warning(
                        "Local renderer %s kept %s: %s",
                        renderer_id,
                        outcome["path"],
                        outcome["error"],
                    )
        if self._registry.selected_id == saved.renderer_id:
            self._registry.select(renderer_id)

    async def _copy(self, renderer_id: str) -> None:
        snapshot = await self._read(renderer_id)
        self._prefs.set_local_renderer(
            RendererSettingsCopy(renderer_id, restorable(snapshot))
        )
