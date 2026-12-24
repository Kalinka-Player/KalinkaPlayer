import asyncio
import logging
import time
from typing import Optional

from kalinka_plugin_sdk import ConfigIssue, ConfigOption, ModuleHealthState, ModuleState
from kalinka_plugin_sdk.plugin import OutputDevicePluginContext, OutputDevicePlugin
from kalinka_plugin_sdk.ext_device import ExternalOutputDevice

from .config_model import CHOOSE_RECEIVER, KalinkaPluginMusiccastConfig
from .musiccast import KalinkaPluginMusiccastDevice, find_receivers, refresh_inputs
from .options import ReceiverOptions

logger = logging.getLogger(__name__)


class KalinkaPluginMusiccast(OutputDevicePlugin):
    REQUIRES_SDK = ">=3.30,<4"
    PLUGIN_ID = "musiccast"
    CONFIG_MODEL = KalinkaPluginMusiccastConfig
    # The setup wizard asks for choices before it saves the enable switch.
    SETUP_WHEN_DISABLED = True

    def __init__(self):
        self._device = None
        self._options = ReceiverOptions(KalinkaPluginMusiccastConfig())
        self._scan: asyncio.Task | None = None
        self._next_scan = 0.0

    def get_interface(self) -> Optional[ExternalOutputDevice]:
        return self._device

    async def setup(self, context: OutputDevicePluginContext) -> None:
        config = KalinkaPluginMusiccastConfig(**context.config.model_dump())
        if config.enabled:
            self._device = KalinkaPluginMusiccastDevice(
                config, context.emitter, context.listener
            )
            self._options = self._device.options
            await self._device.start()
        else:
            self._options = ReceiverOptions(config)
        self._refresh_receivers()

    async def get_state(self) -> ModuleState:
        if self._device is None:
            return ModuleState(state=ModuleHealthState.DISABLED)
        if self._options.config.device_id == CHOOSE_RECEIVER:
            return ModuleState(
                state=ModuleHealthState.WARNING,
                message="Choose your MusicCast receiver again to identify it by device ID.",
            )
        if self._options.ambiguous:
            return ModuleState(
                state=ModuleHealthState.WARNING,
                message="Several MusicCast receivers found. Choose one in settings.",
            )
        return ModuleState(state=ModuleHealthState.READY)

    async def resolve_options(self, path: str) -> list[ConfigOption]:
        choices = self._options.choices(path)
        if path == "device_id":
            self._refresh_receivers()
        return choices

    def _refresh_receivers(self) -> None:
        if self._scan is not None and not self._scan.done():
            return
        if time.monotonic() < self._next_scan:
            return
        if self._device and not self._device.ready:
            # The connection worker already scans every interface.
            return
        self._next_scan = time.monotonic() + 60
        self._scan = asyncio.create_task(self._browse())

    async def _browse(self) -> None:
        try:
            receivers = await find_receivers(1)
            # SSDP replies can be lost. Retry a missed receiver before
            # replacing a useful settings menu for the next minute.
            if not receivers or self._options.receivers.keys() - receivers.keys():
                receivers.update(await find_receivers(3))
            self._options.discovered(receivers)
            await refresh_inputs(self._options, self._device)
        except Exception as exc:
            logger.debug("Receiver search failed (%s)", type(exc).__name__)

    async def validate_config(
        self, candidate: KalinkaPluginMusiccastConfig, changed: frozenset[str]
    ) -> list[ConfigIssue]:
        if not candidate.enabled or not changed.intersection(
            {"enabled", "device_id", "zone_name", "connected_input"}
        ):
            return []
        if candidate.device_id == CHOOSE_RECEIVER or (
            not candidate.device_id and len(self._options.receivers) > 1
        ):
            return [
                ConfigIssue(path="device_id", message="Choose a MusicCast receiver.")
            ]
        zones = self._options.zones_for(candidate.device_id)
        if not zones:
            return []
        zone = next((z for z in zones if z.value == candidate.zone_name), None)
        if zone is None:
            return [
                ConfigIssue(path="zone_name", message="Choose a zone on this receiver.")
            ]
        if not any(
            i.value == candidate.connected_input for i in zone.child_options or []
        ):
            return [
                ConfigIssue(
                    path="connected_input",
                    message="Choose a wired input on this receiver.",
                )
            ]
        return []

    async def shutdown(self) -> None:
        if self._scan is not None:
            self._scan.cancel()
            await asyncio.gather(self._scan, return_exceptions=True)
            self._scan = None
        if self._device:
            await self._device.terminate()
        self._device = None
