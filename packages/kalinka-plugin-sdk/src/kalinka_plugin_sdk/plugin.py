from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, ClassVar, Generic, Mapping, Optional, TypeVar
from .api import EventEmitter, EventListener, LoggerAPI, PlayQueueController
from .config_feedback import ConfigIssue, ConfigOption
from .dynamic_fields import DynamicFieldDecl
from .direct_playback import DirectPlayback
from .external_playback import ExternalPlayback
from .live_audio import LiveAudio
from .embedding import TextEmbedder
from .transcoder import Transcoder
from .events import PlayQueueEventType, PlayQueueEvent, PlayQueueState
from .ext_device_events import ExtDeviceEventType, ExtDeviceEvent, ExtDeviceState
from .module_config import ModuleConfig
from .module_health import ModuleHealthState, ModuleState
from .optional_packages import OptionalPackageSpec
from .inputmodule import InputModule
from .ext_device import ExternalOutputDevice
from .receiver_control import ReceiverControl, ReceiverDescriptor


class PluginType(Enum):
    """Enumeration of plugin types."""

    INPUT_MODULE = "input_module"
    OUTPUT_DEVICE = "output_device"


class PluginException(Exception):
    """Base exception for plugin-related errors."""

    pass


class PluginSetupException(PluginException):
    """Raised when plugin setup fails."""

    pass


class PluginInterfaceException(PluginException):
    """Raised when plugin interface is invalid."""

    pass


# Type variable for plugin interfaces
T = TypeVar("T", InputModule, ExternalOutputDevice, None)


@dataclass
class PluginContextBase:
    """Services available for the lifetime of one plugin instance.

    @param save_secrets SDK 3.30. On the event loop, persist a mapping of
        plugin-relative password fields to strings together. Updates the live
        configuration without calling config_changed. Raises on failure.
        None on servers without this facility.
    """

    logger: LoggerAPI
    plugin_id: str
    sdk_version: str  # the SDK distribution version, kalinka_plugin_sdk.__version__
    config: ModuleConfig
    listener: EventListener[PlayQueueEventType, PlayQueueEvent, PlayQueueState]
    # Server-owned shared text embedder (SDK 1.2+). One model instance serves
    # every plugin and the server itself — plugins must not load their own.
    # kw_only so this defaulted field can live on the base without breaking
    # subclasses that declare required positional fields.
    embedder: Optional[TextEmbedder] = field(default=None, kw_only=True)
    # SDK 3.30: decodes and converts audio. None on an older server; there, but
    # not `available`, while the server's transcoder is not running.
    transcoder: Optional[Transcoder] = field(default=None, kw_only=True)
    # SDK 3.23: tells the server that what get_state() or the interface's
    # capabilities() answer has moved, so clients learn it now rather than at
    # the next health check. Call it on the event loop; calls made close
    # together are answered by one check. None on an older server.
    report_state_changed: Callable[[], None] | None = field(
        default=None, kw_only=True
    )
    save_secrets: Callable[[Mapping[str, str]], None] | None = field(
        default=None, kw_only=True, repr=False
    )


CTX_TYPE = TypeVar("CTX_TYPE", bound=PluginContextBase)
PLUGIN_CLASS = TypeVar("PLUGIN_CLASS", bound=InputModule | ExternalOutputDevice)


class PluginBase(ABC, Generic[PLUGIN_CLASS, CTX_TYPE]):
    PLUGIN_ID: str
    # A PEP 440 specifier for the SDK this plugin was written for, such as
    # ">=3,<4". The server does not set up a plugin whose specifier excludes
    # the installed SDK.
    REQUIRES_SDK: str
    PLUGIN_TYPE: PluginType
    CONFIG_MODEL: type[ModuleConfig]

    # Optional: plugins with internal sub-features can declare dynamic
    # fields here. The server reads this at load time to build the
    # presentation schema and the resolver registry. The default is empty.
    DYNAMIC_FIELDS: ClassVar[dict[str, DynamicFieldDecl]] = {}

    # Optional: pip packages the plugin installs on demand rather than
    # depending on outright, keyed by the token install requests use. The
    # server reads this at load time to build the global allow-list, and
    # the deb build exports it to a root-owned manifest. The default is
    # empty — a plugin whose dependencies are all hard needs no entry.
    OPTIONAL_PACKAGES: ClassVar[dict[str, OptionalPackageSpec]] = {}

    @abstractmethod
    async def setup(self, context: CTX_TYPE) -> None:
        """Called when the plugin is being loaded. Initialize resources here.

        Raises:
            PluginSetupException: If setup fails
        """
        ...

    async def shutdown(self) -> None:
        """Called when the plugin is being unloaded. Clean up resources here.
        Should not raise exceptions - log errors instead.

        SDK 3.21: also called while the server runs — after a settings
        change the plugin did not take in itself, before its package is
        updated or removed, or when it is switched off — and the same class
        may be set up again right after. So everything acquired in
        ``setup()`` goes here: bus subscriptions, sockets and ports, worker
        threads and processes, open readers and live captures (retired, so
        their streams end). The server allows 15 seconds and then carries
        on without waiting.
        """
        pass

    def get_interface(self) -> Optional[PLUGIN_CLASS]:
        """Return the plugin's specific interface if applicable."""
        return None

    async def get_state(self) -> ModuleState:
        """Return the plugin's current health roll-up.

        Asked every few seconds while the server runs. The plugin is
        responsible for keeping enough internal bookkeeping (sub-feature
        states, optional package availability) to answer cheaply — this
        should not perform I/O on the hot path.

        Default implementation reports READY with no message. Plugins
        with internal sub-features should override.
        """
        return ModuleState(state=ModuleHealthState.READY)

    async def resolve_dynamic_field(self, path: str) -> Any:
        """Resolve the current value of a dynamic field declared via
        ``DYNAMIC_FIELDS``.

        ``path`` is the key from ``DYNAMIC_FIELDS`` (e.g. "searcher.status").
        Raises ``KeyError`` if the path is unknown; the server treats this
        as a 404 for the caller.
        """
        raise KeyError(path)

    async def resolve_options(self, path: str) -> list[ConfigOption]:
        """Values to suggest for the config field at ``path``.

        Declared on the field itself with
        ``json_schema_extra={"dynamic_options": True}``; ``path`` is that
        field's path inside this plugin's config model (e.g.
        "music_folders"). For a list field the options are suggestions for
        one item of it. A field inside the entries of a
        :data:`~kalinka_plugin_sdk.config_records.Records` collection is
        named by the collection and its path within an entry
        ("music_sources.location.host"), whichever entry is being edited.

        Suggestions, not a closed set: the user may pick one or type
        something else entirely, so returning nothing is an ordinary
        answer and never an error.

        @note Called on every read of the settings page, so it must answer
            from state the plugin already holds. A plugin whose answer needs
            the network starts that work in the background and returns what
            it knows now; the next read picks up the rest.
        @raise KeyError If ``path`` is not a field this plugin offers
            suggestions for. Raise it carrying ``path`` and nothing else —
            that is what tells the refusal apart from a lookup that failed
            inside the resolver, which is reported as the fault it is.
        """
        raise KeyError(path)

    async def validate_config(
        self, candidate: ModuleConfig, changed: frozenset[str]
    ) -> list[ConfigIssue]:
        """Judge configuration the user has staged but not yet saved.

        For what the type system cannot say: that a folder exists, that a
        share names more than its server, that two entries are the same
        place written twice. An ERROR issue refuses the save; a WARNING is
        shown beside the field and saved regardless.

        @param candidate This plugin's config with the staged changes
            applied — a copy, and never the live configuration. The plugin
            reads it and lets it go: it is not the configuration it is
            running under, and acting on it would apply changes the user
            may still discard.
        @param changed Paths within ``candidate`` the user actually edited,
            so a plugin can skip checks nothing touched. Probing costs
            network round trips, which the settings page pays for while the
            user types.
        @return One issue per problem, empty when there is nothing to say.

        @note Called for a dry run as the user edits and again before the
            save. It must be free of side effects and bounded in time.
        """
        return []

    async def config_changed(self, changed: frozenset[str]) -> Optional[bool]:
        """SDK 3.20: the user saved settings of this plugin.

        Called after the save is committed and persisted, with the paths
        that changed inside this plugin's config. The live config already
        holds the new values; a plugin that copied any of them at setup
        takes them in here, so the change applies without a restart.

        SDK 3.21: a field declaring both ``one_shot`` and ``apply_immediately``
        in json_schema_extra is durably reset before this call. Its armed
        value is visible during the callback and reset in memory afterwards.
        Copy the action's arguments before scheduling work. Ordinary one-shot
        fields retain their next-setup behavior.

        @return SDK 3.21: True when the change is taken in. Anything else —
            None, an exception, a timeout — and the server shuts the plugin
            down and sets it up again on the live config, so a plugin that
            reads its settings only at ``setup()`` needs no code here. A
            plugin that handles some paths and not others returns True only
            for the saves it handled whole.
        @note Bounded by the server's per-call timeout. Long work, such as
            a rescan, is started here and left to run.
        """
        return None

    async def server_name_changed(self) -> None:
        """SDK 3.21: reconcile an inherited receiver name after a saved rename."""
        return None

    async def required_packages(self) -> list[str]:
        """Return optional-package keys the plugin would need to install
        given its *current* in-memory config.

        Called by the server after each save of a setting, when the plugin
        is set up or taken down while the server runs, and on restart, to
        queue installs when a user enables a sub-feature whose packages
        aren't yet importable.
        Keys must come from this plugin's ``OPTIONAL_PACKAGES`` (or
        another loaded plugin's — the server validates against the
        global registry). The default returns ``[]``: thin plugins
        without optional deps need not implement this.

        The plugin reads its *current* config (typically via the context
        captured at setup time), not the config at last setup, so this
        reflects any changes the user has just staged through
        ``PUT /server/config``.

        SDK 3.21: a save applies without a restart, so the field that turns
        such a feature on is tagged
        ``json_schema_extra={"apply": "restart_required"}``. The app then
        saves and restarts in one step, the server leaves that save for the
        restart, and the restart installs what this method names.
        """
        return []


@dataclass
class InputPluginContext(PluginContextBase):
    """Context provided to input module plugins."""

    playqueue: PlayQueueController
    # SDK 3.4+: plays on the renderer outside the play queue. None on a server
    # that cannot, so a plugin checks before relying on it.
    direct_playback: Optional[DirectPlayback] = field(default=None, kw_only=True)
    # SDK 3.7+: ownership and metadata for plugins with their own audio engine.
    external_playback: Optional[ExternalPlayback] = field(default=None, kw_only=True)
    # SDK 3.21+: receiver PCM whose lifetime is independent of its output route.
    live_audio: Optional[LiveAudio] = field(default=None, kw_only=True)
    # SDK 3.21: read the current server name, and invalidate receiver state.
    server_name: Callable[[], str] | None = field(default=None, kw_only=True)
    receiver_changed: Callable[[], None] | None = field(default=None, kw_only=True)


@dataclass
class OutputDevicePluginContext(PluginContextBase):
    """Context provided to output device plugins."""

    emitter: EventEmitter[ExtDeviceEvent, ExtDeviceState]


@dataclass
class InputModulePlugin(PluginBase[InputModule, InputPluginContext]):
    """Base class for input module plugins."""

    PLUGIN_TYPE = PluginType.INPUT_MODULE
    SETUP_WHEN_DISABLED: ClassVar[bool] = False
    RECEIVER: ClassVar[ReceiverDescriptor | None] = None

    def get_receiver_control(self) -> ReceiverControl | None:
        return None


@dataclass
class OutputDevicePlugin(PluginBase[ExternalOutputDevice, OutputDevicePluginContext]):
    """Base class for output device plugins."""

    PLUGIN_TYPE = PluginType.OUTPUT_DEVICE


def validate_plugin_consistency(plugin: PluginBase) -> bool:
    """Validate that plugin type matches its interface capabilities."""
    plugin_type = plugin.PLUGIN_TYPE

    if plugin_type == PluginType.INPUT_MODULE:
        return isinstance(plugin, InputModulePlugin)
    elif plugin_type == PluginType.OUTPUT_DEVICE:
        return isinstance(plugin, OutputDevicePlugin)

    return False


def cast_plugin_interface(
    plugin: PluginBase,
) -> InputModule | ExternalOutputDevice | None:
    """Safely cast plugin to its interface type."""
    if isinstance(plugin, (InputModulePlugin, OutputDevicePlugin)):
        interface = plugin.get_interface()
        if validate_plugin_consistency(plugin):
            return interface
    return None
