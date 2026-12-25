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
import hashlib
import logging
import re
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional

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

_ASOUND = Path("/proc/asound")


def _alsa_card(device: str) -> str | None:
    """Follow soundCardOf in the renderer's OutputDeviceWatch."""
    plugin, _, arguments = device.partition(":")
    if not arguments:
        return None
    parts = arguments.split(",")
    for part in parts:
        if part.startswith("CARD="):
            return part.removeprefix("CARD=").strip('"') or None
    if (
        plugin in {"hw", "plughw", "hdmi", "iec958", "sysdefault", "dmix"}
        and "=" not in parts[0]
    ):
        return parts[0].strip('"') or None
    return None


def _card_model(device: str) -> str | None:
    """Match the local output without opening it or retaining a unit identifier.

    An ALSA id like AUDIO can name an entirely different USB DAC on another
    box. Compare the driver, short model name and USB vendor/product too.
    Leave out the transient card index and the long name, which often
    includes a bus address.
    """
    card_id = _alsa_card(device)
    if not card_id or card_id.isdecimal():
        return None
    try:
        for line in (_ASOUND / "cards").read_text().splitlines():
            #  1 [AUDIO          ]: USB-Audio - SMSL USB AUDIO
            card = re.fullmatch(r"\s*(\d+)\s+\[([^\]]+)\]:\s*(\S+) - (.+)", line)
            if not card or card[2].strip() != card_id:
                continue
            index, _, driver, name = card.groups()
            usb = ""
            if driver == "USB-Audio":
                usb = (_ASOUND / f"card{index}" / "usbid").read_text().strip()
                if not re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}", usb):
                    return None
            model = f"{device}\n{driver}\n{name}\n{usb}"
            return hashlib.sha256(model.encode()).hexdigest()
    except (OSError, UnicodeError):
        pass
    return None


def _needs_same_card(path: str, value: str) -> bool:
    return path in {
        "output.direct_mode",
        "output.format_change_delay_ms",
        "output.reopen_on_format_change",
    } or (path == "output.dsd_mode" and value in {"native", "dop"})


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

    def ready(self, renderer_id: str) -> Optional[asyncio.Task]:
        """The renderer has been welcomed and can answer settings requests.

        @return The work this starts; None for a renderer that needs none.
        """
        return self._spawn(renderer_id, self._reconcile)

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

    def _spawn(
        self, renderer_id: str, work: Callable[[str], Awaitable[None]]
    ) -> Optional[asyncio.Task]:
        if not self._connected_here(renderer_id):
            return None
        task = asyncio.create_task(self._serialised(renderer_id, work))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _serialised(
        self, renderer_id: str, work: Callable[[str], Awaitable[None]]
    ) -> None:
        async with self._lock:
            if not self._connected_here(renderer_id):
                return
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
        restricted = [
            path for path, value in changes.items() if _needs_same_card(path, value)
        ]
        matched = False
        device = changes.get("output.device")
        if device and _alsa_card(device):
            # Check before switching. A different DAC can share the saved ALSA
            # id, and even a reboot can change which card an index refers to.
            session = self._registry.require_session(renderer_id)
            model = saved.card_model
            current = await asyncio.to_thread(_card_model, device) if model else None
            if self._registry.require_session(renderer_id) is not session:
                raise RendererUnavailable("Renderer reconnected during restore")
            if not model or current != model:
                logger.info(
                    "Keeping the current output of %s, saved card unverified",
                    renderer_id,
                )
                del changes["output.device"]
            elif restricted:
                del changes["output.device"]
                matched = await self._select_output(renderer_id, device, model)
        if restricted and not matched:
            logger.info(
                "Cannot confirm the saved sound card for %s, skipping %s",
                renderer_id,
                ", ".join(restricted),
            )
            for path in restricted:
                del changes[path]
        if changes:
            await self._apply(renderer_id, changes)
        if self._registry.selected_id == saved.renderer_id:
            self._registry.select(renderer_id)

    async def _select_output(self, renderer_id: str, device: str, model: str) -> bool:
        session = self._registry.require_session(renderer_id)

        def check_session() -> None:
            if self._registry.require_session(renderer_id) is not session:
                raise RendererUnavailable("Renderer reconnected during restore")

        # A renderer can reject the device and still accept every other field
        # in one request. Confirm the selection before sending its overrides.
        applied = await self._apply(renderer_id, {"output.device": device})
        current = await asyncio.to_thread(_card_model, device)
        check_session()
        if applied.get("output.device") != device or current != model:
            return False

        # Another controller may have switched outputs since the acknowledgement.
        snapshot = await self._read(renderer_id)
        check_session()
        return dict(restorable(snapshot)).get("output.device") == device

    async def _apply(self, renderer_id: str, changes: dict[str, str]) -> dict[str, str]:
        result = await self._write(renderer_id, changes)
        applied = {}
        for outcome in result["outcomes"]:
            if outcome["applied"]:
                applied[outcome["path"]] = outcome["value"]
            else:
                logger.warning(
                    "Local renderer %s kept %s: %s",
                    renderer_id,
                    outcome["path"],
                    outcome["error"],
                )
        return applied

    async def _copy(self, renderer_id: str) -> None:
        snapshot = await self._read(renderer_id)
        settings = restorable(snapshot)
        device = dict(settings).get("output.device")
        model = await asyncio.to_thread(_card_model, device) if device else None
        self._prefs.set_local_renderer(
            RendererSettingsCopy(renderer_id, settings, model)
        )
