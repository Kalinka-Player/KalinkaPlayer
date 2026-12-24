"""Pydantic models for Kalinka configuration.

Per-field UI metadata is carried in `Field(json_schema_extra=...)` with keys
recognized by the presentation emitter:

    widget       — one of the values of presentation_schema.Widget.
                   "password" marks a credential: the server never sends
                   it to a client nor writes it to a log (config_secrets)
    help         — inline sublabel / help text shown under the label
    importance   — "simple" | "expert" (default: "expert")
    setup        — "required" | "prompt" | "hidden" (default: "hidden")
    constraints  — dict with slider_min/slider_max/step/unit (merges with
                   Pydantic's own ge/le/etc.)
    inline       — on a nested model: no section of its own; its fields
                   render among the parent's, where it is declared. For a
                   group without its own ``enabled`` toggle, whose field
                   titles read on their own.
    readonly     — True: shown, never written through PUT /server/config;
                   only the overrides file sets it
    own_screen   — on a record collection: edited on a screen of its own,
                   so the settings page does not describe it

The default tier for unmarked fields is EXPERT — they're reachable only
through the about:config-style search. To put a field on the main
settings page (mandatory or frequently changed), tag it
``"importance": "simple"`` explicitly.

An ``importance`` on a KalinkaConfig member tags the whole *section*
instead, where the default is the other way round: a section shows up as
soon as one of its fields is simple, and ``"expert"`` hides the group
whatever its fields say.

``setup`` is a separate axis and says nothing about the tier: it is what
the app's first-run wizard asks for. Tag a field ``"required"`` when the
owning module cannot work without an answer (such a field must default
to empty), ``"prompt"`` when the default works but the choice is worth
making early. Everything else stays hidden from the wizard.

The General page is the sections below in declaration order, each named
by its ``title``, so field order here is the order the app renders.
"""

import os
from enum import Enum
from typing import Annotated, Any, ClassVar, Literal, Union

from pydantic import AfterValidator, BaseModel, Field

from kalinka_plugin_sdk import paths
from kalinka_plugin_sdk.config_records import ConfigRecord, Records


# Shared extras — keeps audit-tagging consistent across the file.
_SIMPLE: dict[str, Any] = {"importance": "simple"}
_PROMPT: dict[str, Any] = {"setup": "prompt"}

# On a section, "expert" hides the group even if a field below turns simple.
_EXPERT_SECTION: dict[str, Any] = {"importance": "expert"}

# Release hosting the MiniLM text encoder (model.onnx + tokenizer.json are
# appended at fetch time). Same release the Jamendo mood index ships from —
# the index is built in this model's embedding space.
_MINILM_RELEASE = (
    "https://github.com/Kalinka-Player/KalinkaPlayer/releases/download/jamendo-ai-v1"
)

# Settings saved before the repository moved still name its former owner, and
# that name would serve whoever registers it next.
_FORMER_REPO_URL = "https://github.com/madenvel/KalinkaPlayer/"
_REPO_URL = "https://github.com/Kalinka-Player/KalinkaPlayer/"


def _moved(url: str) -> str:
    if url.startswith(_FORMER_REPO_URL):
        return _REPO_URL + url.removeprefix(_FORMER_REPO_URL)
    return url


class LogLevel(str, Enum):
    debug = "debug"
    info = "info"
    warning = "warning"
    error = "error"


class ServerConfig(BaseModel):
    service_name: str = Field(
        default="My Kalinka Service",
        title="Service name",
        json_schema_extra={
            "help": "Name shown in the app and inherited by receivers without a custom name. Changing it can end AirPlay playback.",
            **_SIMPLE,
            **_PROMPT,
        },
    )
    interface: str = Field(
        default="all",
        title="Network interface",
        json_schema_extra={
            "apply": "restart_required",
            "help": 'Network connection the server listens on — "all" is right for most setups',
        },
    )
    port: int = Field(
        default=8000,
        title="Port",
        json_schema_extra={
            "apply": "restart_required",
            "help": (
                "Port the app uses to connect to this server. After a change, "
                "apps, browsers and renderers given this address by hand must "
                "be pointed at the new port"
            ),
            "widget": "number_input",
            "constraints": {"ge": 1, "le": 65535},
        },
    )
    log_level: LogLevel = Field(
        default=LogLevel.info,
        title="Log level",
    )
    update_check: bool = Field(
        default=True,
        title="Check for updates",
        json_schema_extra={
            "help": (
                "Ask GitHub once an hour whether a new release is out. When "
                "off, the app offers no updates and auto upgrade cannot run"
            ),
            **_SIMPLE,
        },
    )
    auto_upgrade: bool = Field(
        default=False,
        title="Auto upgrade",
        json_schema_extra={
            "help": (
                "Install server updates automatically at night (between 3 "
                "and 6 AM) when nothing is playing; the server restarts "
                "itself when done"
            ),
            **_SIMPLE,
        },
    )
    manage_box: bool = Field(
        default=False,
        title="Manage this streamer",
        json_schema_extra={
            "apply": "restart_required",
            "importance": "expert",
            "help": (
                "Apply and restart to install streamer management if it is "
                "missing, or remove it when turned off. Enables the streamer "
                "dashboard, reboot, power off and nearby setup. Requires an "
                "internet connection to install. Supervisor status shows what "
                "is actually installed."
            ),
        },
    )
    supervisor_status: str = Field(
        default="Not checked",
        title="Supervisor status",
        json_schema_extra={
            **_SIMPLE,
            "readonly": True,
            "help": (
                "Installed package state and the result of the last streamer "
                "management change. An installed supervisor may still be "
                "stopped or unreachable."
            ),
        },
    )
    box_power_off_enabled: bool = Field(
        default=False,
        title="Power-off timer",
        json_schema_extra={
            "help": "Power off the streamer after playback stays paused or stopped for the set time.",
        },
    )
    box_power_off_minutes: int = Field(
        default=30,
        ge=1,
        le=1440,
        strict=True,
        title="Power off after",
        json_schema_extra={
            "widget": "number_input",
            "help": "Minutes of inactivity. Playing or buffering starts the countdown over.",
            "constraints": {"unit": "min", "step": 1},
        },
    )
    plugin_catalog_enabled: bool = Field(
        default=True,
        title="Plugin catalog preview",
        json_schema_extra={
            "importance": "expert",
            "help": (
                "Show Plugins in the server menu and fetch the public catalog. "
                "Experimental. A Debian-packaged server also installs and "
                "removes catalog plugins from there, restarting to do so; "
                "catalog signatures are not verified yet. Turn off to stop "
                "fetching the catalog."
            ),
        },
    )
    # App-written when the first-run wizard finishes; expert-tier on purpose.
    oobe_complete: bool = Field(
        default=False,
        title="Initial setup complete",
        json_schema_extra={
            "help": (
                "Set when the app's first-run setup wizard finishes — "
                "reset to run the wizard again from a newly connected app"
            ),
        },
    )
    demo_mode: bool = Field(
        default=False,
        title="Demo mode",
        json_schema_extra={
            "readonly": True,
            "help": (
                "A public demo server: playback and the queue work, every "
                "other change is refused"
            ),
        },
    )


class DisplayRotation(str, Enum):
    r0 = "0"
    r90 = "90"
    r180 = "180"
    r270 = "270"


class DisplayConfig(BaseModel):
    """Read by the kalinka-kiosk package's units, not by the server."""

    enabled: bool = Field(
        default=False,
        title="Now-playing display on this machine",
        json_schema_extra={
            "apply": "restart_required",
            "help": (
                "Show the now-playing display on a screen attached to this "
                "machine, restarted if it ever stops — needs the "
                "kalinka-kiosk package (Raspberry Pi)"
            ),
        },
    )
    rotation: DisplayRotation = Field(
        default=DisplayRotation.r0,
        title="Screen rotation",
        json_schema_extra={
            "apply": "restart_required",
            "help": "Clockwise, in degrees — for a screen mounted on its side or upside down",
        },
    )


class DeviceAutomationConfig(BaseModel):
    auto_power_on: bool = Field(
        default=True,
        title="Auto power on",
        json_schema_extra={
            "help": "Turn on device when playback starts",
            **_SIMPLE,
        },
    )
    auto_power_off: bool = Field(
        default=True,
        title="Auto power off",
        json_schema_extra={
            "help": "Turn off device when playback stops",
            **_SIMPLE,
        },
    )
    auto_off_timeout_seconds: int = Field(
        default=60,
        title="Pause timeout",
        json_schema_extra={
            "help": "Stop paused playback after this many seconds. Zero disables "
            "the timer and all automatic power-off, including when switching devices.",
            "constraints": {"unit": "s"},
            **_SIMPLE,
        },
    )


class QueueConfig(BaseModel):
    """How the play queue carries on past its last track (``kalinka_server.keep_playing``)."""

    keep_playing: bool = Field(
        default=True,
        title="Keep playing",
        json_schema_extra={
            "help": (
                "When the queue reaches its last track, add tracks like the "
                "ones queued, from each source that can suggest them"
            ),
            **_SIMPLE,
        },
    )
    tracks_per_source: int = Field(
        default=1,
        ge=1,
        le=10,
        title="Tracks added per source",
        json_schema_extra={
            "help": (
                "How many tracks each source in the queue adds, from its own "
                "tracks there, when the queue runs out, and how many "
                "\"Add similar tracks\" adds"
            ),
        },
    )


class SearchConfig(BaseModel):
    """Cross-source search tuning: the name matches ranked by
    ``kalinka_server.name_matches`` and the suggestion cards assembled by
    ``kalinka_server.ai_search``."""

    candidate_limit: int = Field(
        default=50,
        ge=1,
        le=200,
        title="Name-match candidates per type",
        json_schema_extra={
            "help": (
                "How many results each source may return per entity type "
                "when matching a name — higher is more thorough but slower"
            ),
        },
    )
    ai_suggestions_limit: int = Field(
        default=20,
        ge=1,
        le=100,
        title="AI suggestions per source",
        json_schema_extra={
            "help": "How many tracks each source shows in its AI suggestions row",
        },
    )
    suggest_min_score: int = Field(
        default=25,
        ge=0,
        le=100,
        title="Search suggestion validation threshold",
        json_schema_extra={
            "help": (
                "How strongly a suggested search must match your library "
                "(0–100) to be offered — higher offers fewer, safer "
                "suggestions"
            ),
        },
    )


class EmbeddingConfig(BaseModel):
    """Shared MiniLM text embedder (kalinka_server.text_embedder) — one model
    instance serving the server and every plugin via the plugin context."""

    model_dir: str = Field(
        # Persistent state dir (<prefix>/var/lib/kalinka), same place the
        # module databases live — NOT the user home, which is read-only on
        # the device. paths.state_dir() honours $KALINKA_PREFIX.
        default_factory=lambda: os.path.join(
            paths.state_dir(), "models", "minilm"
        ),
        title="Text embedding model directory",
        json_schema_extra={
            "apply": "restart_required",
            "help": "Where the shared text-embedding model is stored",
        },
    )
    model_url: Annotated[str, AfterValidator(_moved)] = Field(
        default=_MINILM_RELEASE,
        title="Text embedding model download URL",
        json_schema_extra={
            "apply": "restart_required",
            "help": (
                "Where the model is downloaded from if missing — leave empty "
                "if you manage the files yourself"
            ),
        },
    )


class TranscodeRate(str, Enum):
    source = "source"
    r44100 = "44100"
    r48000 = "48000"
    r88200 = "88200"
    r96000 = "96000"
    r176400 = "176400"
    r192000 = "192000"


class TranscodeFormat(str, Enum):
    flac = "flac"
    wav = "wav"

    @property
    def media_type(self) -> str:
        return f"audio/{self.value}"


class DsdPcmRate(str, Enum):
    auto = "auto"
    x1 = "1x"
    x2 = "2x"
    x4 = "4x"
    x8 = "8x"


class DsdFilter(str, Enum):
    auto = "auto"
    cut30k = "30k"
    cut50k = "50k"
    wide = "wide"


class DsdGain(str, Enum):
    safe = "safe"
    none = "0"
    full = "6"


_NEXT_TRACK = "A change applies from the next track."


class TranscoderConfig(BaseModel):
    """How a track is converted for a renderer that cannot play it as it is.

    The DSD values are the renderer's own (``output.dsd_*``). Plugins that use
    the transcoder say what they want with each track, whatever is set here.
    """

    sample_rate: TranscodeRate = Field(
        default=TranscodeRate.source,
        title="Resample to",
        json_schema_extra={
            "widget": "enum_dropdown",
            "help": "Sample rate of the tracks this server converts",
            "help_details": (
                "The server converts a track only when the renderer cannot "
                "play it as it is, for example DSD on a renderer that plays "
                "only FLAC. This needs the Kalinka transcoder running on the "
                "server’s machine. All other tracks reach the renderer "
                "unchanged, whatever is chosen here.\n\n"
                "**Same as the track** keeps the track’s own rate. Choose a "
                "rate if the renderer or its DAC does not support that one.\n\n"
                + _NEXT_TRACK
            ),
            **_SIMPLE,
        },
    )
    format: TranscodeFormat = Field(
        default=TranscodeFormat.flac,
        title="Format",
        json_schema_extra={
            "widget": "enum_dropdown",
            "help": "What converted tracks are sent to the renderer as",
            "help_details": (
                "Both are lossless and sound the same. If the renderer plays "
                "only one of them, that one is used.\n\n" + _NEXT_TRACK
            ),
            **_SIMPLE,
        },
    )
    dsd_pcm_rate: DsdPcmRate = Field(
        default=DsdPcmRate.auto,
        title="DSD to PCM rate",
        json_schema_extra={
            "widget": "enum_dropdown",
            "help": "The PCM sample rate DSD is converted to",
            "help_details": (
                "Each choice names two rates. Almost all DSD, DSD64 at 2.8 MHz "
                "and its multiples, converts to the first. The second is for "
                "DSD at 3.072 MHz and its multiples, which is rare.\n\n"
                "**Automatic** converts to 176.4 or 192 kHz, or straight to the "
                "rate chosen in Resample to when DSD can convert to it. If "
                "Resample to names another rate, the result is resampled.\n\n"
                "These settings apply only when this server converts DSD. A "
                "renderer that converts it has its own.\n\n" + _NEXT_TRACK
            ),
            **_SIMPLE,
        },
    )
    dsd_filter: DsdFilter = Field(
        default=DsdFilter.auto,
        title="DSD to PCM filter",
        json_schema_extra={
            "widget": "enum_dropdown",
            "help": "The low-pass filter DSD is converted with",
            "help_details": (
                "DSD carries strong ultrasonic noise, rising with frequency "
                "above the audio band. The filter decides how much of it, and "
                "of any music above 20 kHz, reaches the DAC.\n\n"
                "**Automatic** uses 30 kHz for DSD64 and 50 kHz for DSD128 and "
                "higher, whose noise starts higher up.\n\n"
                "**Wide** keeps as much as the PCM rate allows, ultrasonic "
                "noise included. Use it only when the DAC or amplifier filters "
                "ultrasonics itself.\n\n" + _NEXT_TRACK
            ),
            **_SIMPLE,
        },
    )
    dsd_gain_db: DsdGain = Field(
        default=DsdGain.safe,
        title="DSD to PCM level",
        json_schema_extra={
            "widget": "enum_dropdown",
            "help": "Raises DSD converted to PCM, which is recorded below PCM’s full scale",
            "help_details": (
                "Converted as it is, DSD plays about 6 dB quieter than PCM.\n\n"
                "**Safe** raises it by 2.8 dB, so that the highest specified "
                "peak stays just under full scale.\n\n"
                "**+6 dB** brings DSD’s 0 dB to full scale, as many DACs do. "
                "Peaks above it clip.\n\n" + _NEXT_TRACK
            ),
            **_SIMPLE,
        },
    )


class NfsVersion(str, Enum):
    v3 = "3"
    v4 = "4"
    v4_1 = "4.1"
    v4_2 = "4.2"


class NfsMount(ConfigRecord):
    """An NFS export, mounted read-only under the media root."""

    __preview_fields__: ClassVar[list[str]] = ["host", "export"]

    kind: Literal["nfs"] = Field(
        default="nfs",
        title="NFS share",
        description="An export on a NAS, mounted on this server",
        json_schema_extra={"icon": "lan_outlined"},
    )
    label: str = Field(default="", title="Name", json_schema_extra={**_SIMPLE, "help": "How Drives lists it"})
    host: str = Field(default="", title="Server", json_schema_extra=_SIMPLE)
    export: str = Field(
        default="", title="Export", json_schema_extra={**_SIMPLE, "help": "The exported path, such as /volume1/music"}
    )
    version: NfsVersion = Field(default=NfsVersion.v4_2, title="NFS version")
    read_only: bool = Field(default=True, title="Read-only")
    at_start: bool = Field(default=True, title="Mount after restart")


class DiskMount(ConfigRecord):
    """A filesystem on a disk inside this machine, found by its UUID."""

    __preview_fields__: ClassVar[list[str]] = ["fs_uuid"]

    kind: Literal["disk"] = Field(
        default="disk",
        title="Disk on this machine",
        description="A second disk or partition this server should mount",
        json_schema_extra={"icon": "storage_outlined"},
    )
    label: str = Field(default="", title="Name", json_schema_extra={**_SIMPLE, "help": "How Drives lists it"})
    fs_uuid: str = Field(
        default="",
        title="Filesystem",
        json_schema_extra=_SIMPLE,
    )
    read_only: bool = Field(default=True, title="Read-only")
    at_start: bool = Field(default=True, title="Mount after restart")
    #: Plugged in rather than built in, which says where it is listed while away.
    usb: bool = Field(default=False, title="USB drive")


MountRecord = Annotated[Union[NfsMount, DiskMount], Field(discriminator="kind")]


class StorageConfig(BaseModel):
    """Drives and shares this server mounts, under one media root."""

    automount_usb: bool = Field(
        default=True,
        title="Mount USB drives automatically",
        json_schema_extra={
            **_SIMPLE,
            "help": "Read-only, so a drive can be pulled out without ejecting it",
        },
    )
    drives_enabled: bool = Field(
        default=True,
        title="Show drives as a source",
        json_schema_extra={**_SIMPLE, "help": "Browse and play mounted drives without adding them to My Library"},
    )
    mounts: Records[MountRecord] = Field(
        default_factory=list, title="Mounts", json_schema_extra={"own_screen": True}
    )


class KalinkaConfig(BaseModel):
    """Main Kalinka configuration."""

    server: ServerConfig = Field(default_factory=ServerConfig, title="Server")
    device_automation: DeviceAutomationConfig = Field(
        default_factory=DeviceAutomationConfig, title="Device automation"
    )
    queue: QueueConfig = Field(default_factory=QueueConfig, title="Queue")
    transcoder: TranscoderConfig = Field(
        default_factory=TranscoderConfig, title="Transcoder"
    )
    storage: StorageConfig = Field(default_factory=StorageConfig, title="Storage")
    display: DisplayConfig = Field(
        default_factory=DisplayConfig,
        title="Screen",
        json_schema_extra=_EXPERT_SECTION,
    )
    search: SearchConfig = Field(
        default_factory=SearchConfig,
        title="Search",
        json_schema_extra=_EXPERT_SECTION,
    )
    embedding: EmbeddingConfig = Field(
        default_factory=EmbeddingConfig,
        title="Text embedding",
        json_schema_extra=_EXPERT_SECTION,
    )
