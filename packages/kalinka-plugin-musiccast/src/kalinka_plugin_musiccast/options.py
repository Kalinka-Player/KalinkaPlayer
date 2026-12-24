"""Settings choices for a renderer wired directly to a Yamaha receiver."""

from __future__ import annotations

import re

from kalinka_plugin_sdk import ConfigOption

from .config_model import CHOOSE_RECEIVER, KalinkaPluginMusiccastConfig

# Yamaha's input_list mixes physical sockets, streaming services and linked rooms.
_WIRED = re.compile(
    r"(?:hdmi|av|audio|aux|line|optical|coaxial|digital|analog|usb_dac|"
    r"audio_cd|line_cd|cd|v_aux|multi_ch|tv|bd_dvd)\d*"
)
_ZONES = ("main", "zone2", "zone3", "zone4")


def _named(value: str, names: dict[str, str]) -> ConfigOption:
    identifier = re.sub(r"(\D)(\d)", r"\1 \2", value.replace("_", " ")).upper()
    name = names.get(value, "")
    label = name or identifier
    if name and name.replace(" ", "").upper() != identifier.replace(" ", ""):
        label = f"{name} ({identifier})"
    return ConfigOption(value=value, label=label)


def _names(entries: object) -> dict[str, str]:
    if not isinstance(entries, list):
        return {}
    return {
        item["id"]: item["text"].strip()
        for item in entries
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("text"), str)
    }


def zone_options(features: dict, names: dict) -> list[ConfigOption]:
    """Build one receiver's zone and input menus, including renamed sockets."""
    if not isinstance(features.get("zone"), list):
        return []
    input_names = _names(names.get("input_list"))
    zone_names = _names(names.get("zone_list"))
    zones = {}
    for zone in features["zone"]:
        if not isinstance(zone, dict) or zone.get("id") not in _ZONES:
            continue
        inputs = zone.get("input_list")
        if isinstance(inputs, list):
            sockets = dict.fromkeys(
                key for key in inputs if isinstance(key, str) and _WIRED.fullmatch(key)
            )
            key = zone["id"]
            zones[key] = _named(key, zone_names).model_copy(
                update={
                    "child_options": [_named(value, input_names) for value in sockets]
                }
            )
    return [zones[key] for key in _ZONES if key in zones]


class ReceiverOptions:
    """Keep settings reads independent of network latency and other clients' edits."""

    def __init__(self, config: KalinkaPluginMusiccastConfig):
        self.config = config
        self.receivers: dict[str, dict] = {}
        self.zones: dict[str, list[ConfigOption]] = {}
        self.automatic_id: str | None = None
        self.ambiguous = False

    def discovered(self, receivers: dict[str, dict]) -> None:
        self.receivers = receivers
        if not self.config.device_id and not self.automatic_id:
            if len(receivers) > 1:
                self.ambiguous = True
            elif receivers and not self.ambiguous:
                self.automatic_id = next(iter(receivers))

    def zones_for(self, device_id: str) -> list[ConfigOption]:
        if not device_id:
            if self.config.device_id:
                if len(self.receivers) != 1:
                    return []
                device_id = next(iter(self.receivers))
            else:
                device_id = self.automatic_id or ""
        return self.zones.get(device_id, [])

    def choices(self, path: str) -> list[ConfigOption]:
        selected = self.config.device_id
        if path == "device_id":
            result = [
                ConfigOption(
                    value="",
                    label="Automatic (one receiver)",
                    child_options=self.zones_for(""),
                )
            ]
            for key, info in sorted(self.receivers.items()):
                model = info.get("model_name")
                label = info.get("friendly_name") or model or "MusicCast receiver"
                detail = model if model and model != label else None
                result.append(
                    ConfigOption(
                        value=key,
                        label=label,
                        description=detail,
                        child_options=self.zones_for(key),
                    )
                )
            if selected and selected not in self.receivers:
                label = (
                    "Choose a receiver"
                    if selected == CHOOSE_RECEIVER
                    else "Receiver offline"
                )
                result.append(
                    ConfigOption(
                        value=selected,
                        label=label,
                        child_options=self.zones_for(selected),
                    )
                )
            return result
        zones = self.zones_for(selected)
        if path == "zone_name":
            return zones
        if path == "connected_input":
            return next(
                (
                    zone.child_options or []
                    for zone in zones
                    if zone.value == self.config.zone_name
                ),
                [],
            )
        raise KeyError(path)
