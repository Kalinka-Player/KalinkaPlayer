from typing import Any, ClassVar
from pydantic import Field
from kalinka_plugin_sdk.module_config import ModuleConfig

# Fields default to the EXPERT tier (about:config search only). Mark a
# field "simple" to surface it on the main settings page.
_SIMPLE: dict[str, Any] = {"importance": "simple"}

# Independent of the tier: what the app's first-run wizard asks for. Both
# tagged fields describe how the receiver is wired, which no default can
# know, so the wizard asks even though playback starts without them.
_PROMPT: dict[str, Any] = {"setup": "prompt", "dynamic_options": True}

# Keep a former IP selection distinct from automatic discovery until reselected.
CHOOSE_RECEIVER = "select-receiver"


class KalinkaPluginMusiccastConfig(ModuleConfig):
    __module_icon__: ClassVar[str] = "speaker_outlined"
    __preview_fields__: ClassVar[list[str]] = ["device_id", "connected_input"]

    name: str = Field(
        default="musiccast",
        title="MusicCast",
        description=(
            "Control input, volume and power on a Yamaha MusicCast receiver or "
            "speaker."
        ),
        frozen=True,
        exclude=True,
    )
    enabled: bool = Field(
        default=False,
        title="Module enabled",
        json_schema_extra=_SIMPLE,
    )
    device_id: str = Field(
        default="",
        title="MusicCast receiver",
        json_schema_extra={
            "help": "Choose the receiver connected to the renderer. Automatic works "
            "when only one receiver is available.",
            "widget": "enum_dropdown",
            "private": True,
            **_SIMPLE,
            **_PROMPT,
        },
    )
    # A legacy address cannot identify the receiver now using it.
    device_addr: str = Field(default="", exclude=True)
    connected_input: str = Field(
        default="optical1",
        title="Connected input",
        json_schema_extra={
            "help": "Choose the socket on the receiver that the renderer is plugged into.",
            "widget": "enum_dropdown",
            "options_from": "zone_name",
            **_SIMPLE,
            **_PROMPT,
        },
    )
    zone_name: str = Field(
        default="main",
        title="Receiver zone",
        json_schema_extra={
            "help": "Use Main for the receiver’s own speakers. Choose another zone only "
            "if it drives the speakers you want to control.",
            "widget": "enum_dropdown",
            "dynamic_options": True,
            "options_from": "device_id",
        },
    )
    volume_step_to_db: float = Field(
        default=0.5,
        title="Volume step",
        ge=0.5,
        le=5,
        json_schema_extra={"constraints": {"unit": "dB"}},
    )
    discovery_timeout: int = Field(
        default=10,
        title="Discovery timeout",
        ge=5,
        le=60,
        json_schema_extra={"constraints": {"unit": "s"}},
    )

    def reconcile(self, written: frozenset[str]) -> None:
        if self.device_addr:
            if "device_id" not in written:
                self.device_id = CHOOSE_RECEIVER
            self.device_addr = ""
