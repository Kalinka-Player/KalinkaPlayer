import asyncio
import importlib
import logging
import os
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from typing import Any, Callable, Generator, Mapping, MutableMapping

from kalinka_eventbus import EventBus
from kalinka_plugin_sdk import DeviceVolume, ModuleHealthState, ModuleState, paths
from kalinka_plugin_sdk import __version__ as SDK_VERSION
from kalinka_plugin_sdk.datamodel import PlaybackMode, PlaybackState
from kalinka_plugin_sdk.events import (
    PlayQueueState,
    PlayQueueEvent,
    PlayQueueEventType,
)
from kalinka_plugin_sdk.ext_device import ExternalOutputDevice, SupportedFunction
from kalinka_plugin_sdk.ext_device_events import (
    ExtDeviceEvent,
    ExtDeviceEventType,
    ExtDeviceState,
)
from kalinka_plugin_sdk.inputmodule import InputModule
from kalinka_plugin_sdk.module_config import ModuleConfig
from kalinka_plugin_sdk.plugin import (
    InputPluginContext,
    OutputDevicePluginContext,
    PluginBase,
    PluginType,
    cast_plugin_interface,
)
from pydantic import BaseModel, ConfigDict

from .config_model import KalinkaConfig
from .config_overrides import (
    apply_overrides_with_prefix,
    find_one_shot_overrides,
    is_one_shot_field,
    is_immediate_action_field,
    reconcile_config,
    save_overrides,
    store_override,
    to_override_value,
)
from .config_secrets import is_private_path, loggable
from .direct_playback import DirectPlaybackService
from .live_audio import LiveAudioRegistry
from .external_playback import ExternalPlaybackService
from .module_timeout import PLUGIN_CALL_TIMEOUT_S, TimeLimitedInputModule
from .output_capabilities import OutputCapabilityTracker
from .output_device_router import OutputDeviceRouter
from .playback_arbiter import PlaybackArbiter
from .playqueue import PlayQueueImpl
from .renderer_output_device import RendererOutputPlugin
from .renderer_prefs import RendererPreferences
from .renderer_registry import RendererRegistry
from .renderer_sessions import SessionPool
from .repackaged_sources import RepackagedSources
from .scoped_listener import ScopedListener
from .sdk_compat import plugin_sdk_mismatch
from .text_embedder import SharedTextEmbedder
from .track_sources import ModuleTrackSources
from .transcoded_sources import TranscodedSources
from .transcoder_client import TranscoderClient
from kalinka_plugin_sdk.api import PlayQueueController
from kalinka_plugin_sdk.transcoder import Transcoder

logger = logging.getLogger(__name__.split(".")[-1])

# What a plugin may say of itself and still be asked for data.
SERVING_STATES = frozenset({ModuleHealthState.READY, ModuleHealthState.WARNING})
HEALTH_REFRESH_INTERVAL_S = 10.0
# What each input module, then each device, last said of itself, by name.
ModuleReports = tuple[dict[str, ModuleState], dict[str, ModuleState]]


@dataclass
class PlayerContext:
    playqueue: PlayQueueController
    playqueue_eventbus: EventBus[PlayQueueState, PlayQueueEventType, PlayQueueEvent]  # type: ignore[type-var]
    ext_device_eventbus: EventBus[ExtDeviceState, ExtDeviceEventType, ExtDeviceEvent]  # type: ignore[type-var]
    # Shared MiniLM text embedder — one model instance for the server and
    # every plugin (handed out via the plugin contexts). Lazy: loads on
    # first embed() call.
    embedder: SharedTextEmbedder | None = None
    # Resolves which device module owns the active renderer's output. Set by
    # setup() before the plugin scan, so device emitters can be routed.
    device_router: "OutputDeviceRouter | None" = None
    # Who drives the output: the play queue or a plugin that took it over.
    playback_arbiter: "PlaybackArbiter | None" = None
    # An input plugin's handle for playing outside the queue, by plugin id.
    direct_playback_for: "Callable[[str], DirectPlaybackService] | None" = None
    external_playback_for: "Callable[[str], ExternalPlaybackService] | None" = None
    live_audio: "LiveAudioRegistry | None" = None
    # Sources served in a container the renderer plays, in place of their own.
    repackaged: "RepackagedSources | None" = None
    # The transcoder as plugins get it, and the tracks played through it.
    transcoder: "Transcoder | None" = None
    transcoded: "TranscodedSources | None" = None
    server_name: "Callable[[], str] | None" = None
    receiver_changed: "Callable[[str], None] | None" = None


@dataclass
class PreparedPlugin:
    """A plugin as setup left it, and what it last said of its health.

    ``health_state`` is setup's verdict and never changes; ``state`` follows
    the plugin's own reports, so a plugin that set up but cannot serve —
    Jamendo without a client id, Qobuz before it is paired — says so there.
    This is the one place a plugin's health is asked for and kept: input
    modules are served by ``serves`` and output devices drive the output by
    ``reports_ready``, both from the same answer.
    """

    plugin_class: type[PluginBase]
    plugin_instance: PluginBase | None
    health_state: ModuleHealthState
    plugin_context: InputPluginContext | OutputDevicePluginContext
    interface: InputModule | ExternalOutputDevice | None
    error_message: str | None = None
    reported: ModuleState | None = None
    # False from the moment the plugin is being unloaded: nothing new reaches
    # it, whatever setup said and whatever it last reported.
    mounted: bool = True
    _asking: "asyncio.Future[Any] | None" = field(
        default=None, repr=False, compare=False
    )

    @property
    def state(self) -> ModuleState:
        """What the plugin last reported, or how setup left it until it has."""
        if self.reported is not None:
            return self.reported
        return ModuleState(state=self.health_state, message=self.error_message)

    @property
    def set_up(self) -> bool:
        """Whether ``setup()`` ran and the plugin is not being unloaded: the
        instance holds what it opened, whatever it reports of itself — a
        receiver set up while switched off reports DISABLED and still runs."""
        return self.mounted and self.health_state == ModuleHealthState.READY

    @property
    def serves(self) -> bool:
        """Whether requests may reach it: it set up, and says it can answer."""
        return self.set_up and self.state.state in SERVING_STATES

    @property
    def reports_ready(self) -> bool:
        """Whether it set up and its last answer was READY — the stricter test
        for a device given the output."""
        return self.set_up and self.state.state == ModuleHealthState.READY

    async def refresh_state(self) -> None:
        """Ask the plugin how it is now.

        Only a plugin that set up and is not being unloaded is asked; for any
        other, setup's verdict stands, or what the unload said of it. One that
        fails to answer is held at WARNING: an input module stays served, a
        device loses the output, and the modules page says why. A plugin is
        asked once at a time: callers arriving while an answer is still
        pending wait on that same answer, so one stuck on a hung mount never
        claims another thread.
        """
        instance = self.plugin_instance
        if not self.set_up or instance is None:
            return
        try:
            if self._asking is None or self._asking.done():
                self._asking = asyncio.ensure_future(instance.get_state())
                # Retrieved here, or asyncio would log a late failure's text.
                self._asking.add_done_callback(
                    lambda asked: asked.cancelled() or asked.exception()
                )
            asking = self._asking
            # Not wait_for(shield()): shield logs a late failure's text itself.
            await asyncio.wait({asking}, timeout=PLUGIN_CALL_TIMEOUT_S)
            if not self.mounted or self.plugin_instance is not instance:
                # Unloaded meanwhile: whatever it answered was the old instance's.
                return
            if not asking.done():
                raise TimeoutError
            if asking.cancelled():
                self._hold_at_warning(asyncio.CancelledError.__name__)
                return
            reported = asking.result()
            if not isinstance(reported, ModuleState):
                raise TypeError(f"get_state() returned {type(reported).__name__}")
            self.reported = reported
        except Exception as e:
            # The type only: a plugin's exception text may carry a credential.
            self._hold_at_warning(type(e).__name__)

    def cancel_pending(self) -> None:
        """Drop a health check still waiting on the plugin: it is going away."""
        if self._asking is not None and not self._asking.done():
            self._asking.cancel()
        self._asking = None

    def _hold_at_warning(self, failure: str) -> None:
        self.reported = ModuleState(
            state=ModuleHealthState.WARNING,
            message=f"Its health check failed ({failure}).",
        )
        logger.warning(
            "Plugin %s get_state() failed (%s)",
            self.plugin_context.config.name,
            failure,
        )

    @classmethod
    async def setup(cls, 
              plugin_class: type[PluginBase],
              plugin_context: InputPluginContext | OutputDevicePluginContext):
        """Setup the module with the provided components."""
        plugin_instance = plugin_class()
        health_state = ModuleHealthState.DISABLED
        interface = None
        if plugin_context.config.enabled is True or getattr(
            plugin_class, "SETUP_WHEN_DISABLED", False
        ):
            await plugin_instance.setup(plugin_context)
            health_state = ModuleHealthState.READY
            interface = cast_plugin_interface(plugin_instance)
            if (
                plugin_class.PLUGIN_TYPE == PluginType.INPUT_MODULE
                and interface is not None
            ):
                # Enforce the SDK latency contract: every call into an input
                # module must finish within the per-call budget, regardless
                # of what the module does (see module_timeout).
                interface = TimeLimitedInputModule(
                    interface, plugin_context.plugin_id
                )
        else:
            logger.info(
                f"Plugin {plugin_class.PLUGIN_ID} is disabled in configuration - skipping setup"
            )

        return cls(
            plugin_class=plugin_class,
            plugin_instance=plugin_instance,
            health_state=health_state,
            plugin_context=plugin_context,
            interface=interface,
            reported=(
                ModuleState(state=ModuleHealthState.DISABLED)
                if not plugin_context.config.enabled else None
            ),
        )

    async def shutdown(self):
        """Shutdown the module if it has a shutdown method."""
        if self.plugin_instance:
            await self.plugin_instance.shutdown()


@dataclass
class PreparedModuleCollection:
    """A collection to hold prepared input modules and devices."""

    prepared_input_modules: dict[str, PreparedPlugin] = field(default_factory=dict)
    prepared_devices: dict[str, PreparedPlugin] = field(default_factory=dict)
    # Sources the server provides itself, reached by name like a plugin's for
    # what they serve, but neither configured nor listed as plugins.
    core_input_modules: dict[str, InputModule] = field(default_factory=dict)
    enabled_input_modules: set[str] = field(default_factory=set)
    player_context: PlayerContext | None = None
    # Set by ``scan_and_setup_plugins`` when a plugin's setup mutated
    # config fields that came from the overrides file. The caller
    # (``create_app``) reads this to decide whether to re-persist the
    # overrides dict so the mutations survive a restart.
    overrides_dirty: bool = False
    # Path of the overrides file, so one-shot triggers can be reset on disk
    # *before* the owning plugin acts on them (see _consume_one_shot_overrides).
    # None disables the disk persist (in-memory reset only — used by tests).
    overrides_file: str | None = None
    _on_changed: Callable[[], None] | None = field(default=None, repr=False)
    _published: ModuleReports | None = field(default=None, repr=False)
    _reported: bool = field(default=False, repr=False)
    _republishing: "asyncio.Task[None] | None" = field(default=None, repr=False)
    _republishing_stopped: bool = field(default=False, repr=False)

    def enabled_input_module(self, name: str) -> InputModule | None:
        """The input module ``name`` while it is enabled and set up, else None."""
        if name not in self.enabled_input_modules and name not in self.core_input_modules:
            return None
        return self.set_up_input_module(name)

    def set_up_input_module(self, name: str) -> InputModule | None:
        """The input module ``name`` if it set up, whatever it reports now.

        Playback goes through this rather than :meth:`enabled_input_module`:
        a track already queued or streaming is the module's own to refuse, and
        one reporting an error for a moment must not cut it off.
        """
        core = self.core_input_modules.get(name)
        if core is not None:
            return core
        prepared = self.prepared_input_modules.get(name)
        if (
            prepared is None
            or not prepared.mounted
            or prepared.health_state != ModuleHealthState.READY
        ):
            return None
        interface = prepared.interface
        return interface if isinstance(interface, InputModule) else None

    def prepared(self, name: str) -> PreparedPlugin | None:
        """The plugin ``name``, input module or device, as it stands."""
        return self.prepared_input_modules.get(name) or self.prepared_devices.get(name)

    def remove(self, name: str) -> None:
        """Forget the plugin ``name``; its package is gone."""
        self.prepared_input_modules.pop(name, None)
        self.prepared_devices.pop(name, None)
        self._update_enabled_input_modules()

    def find_class(self, name: str) -> type[PluginBase] | None:
        """The class behind the entry point whose plugin id is ``name``, read
        afresh from what is installed now."""
        importlib.invalidate_caches()
        for plugin_name, plugin_class in self._scan_entry_points():
            if plugin_name == name:
                return plugin_class
        return None

    def serving_input_modules(self) -> list[InputModule]:
        """Every input module that can be asked for content now: the enabled
        plugins that set up, and the server's own."""
        plugins = (self.enabled_input_module(name) for name in sorted(self.enabled_input_modules))
        return [*(m for m in plugins if m is not None), *self.core_input_modules.values()]

    def _update_enabled_input_modules(self):
        """Update the set of enabled input module names."""
        self.enabled_input_modules = {
            name
            for name, module in self.prepared_input_modules.items()
            if module.serves
        }

    def set_on_changed(self, on_changed: Callable[[], None]) -> None:
        """Call ``on_changed`` after each refresh in which some plugin says
        something new of itself, and once now, so the subscriber starts from
        what the plugins say rather than from their first change."""
        self._on_changed = on_changed
        self._published = self._reports()
        on_changed()

    def _reports(self) -> ModuleReports:
        # Copies: a plugin may answer with one instance it edits in place.
        return (
            {
                name: p.state.model_copy(deep=True)
                for name, p in self.prepared_input_modules.items()
            },
            {
                name: p.state.model_copy(deep=True)
                for name, p in self.prepared_devices.items()
            },
        )

    async def refresh_health(self, *, publish: bool = False) -> None:
        """Ask every plugin how it is, let requests reach only the input
        modules that say they can serve, and tell the subscriber when any
        says something new — which is also the only way the set served can
        change. ``publish`` tells it regardless, for what a report does not
        carry, such as a setting just saved."""
        await asyncio.gather(
            *(
                plugin.refresh_state()
                for plugin in (
                    *self.prepared_input_modules.values(),
                    *self.prepared_devices.values(),
                )
            )
        )
        self._update_enabled_input_modules()
        reports = self._reports()
        # Not against the last refresh: the output router asks its device too.
        if self._on_changed is not None and (publish or reports != self._published):
            self._on_changed()
            self._published = reports

    def report_state_changed(self) -> None:
        """A plugin says its state or its capabilities moved: ask every plugin
        and publish now, rather than at the next check, which publishes only a
        changed state. Reports made before that refresh begins share it."""
        if self._republishing_stopped:
            return
        self._reported = True
        if self._republishing is None or self._republishing.done():
            self._republishing = asyncio.get_running_loop().create_task(
                self._republish_reported()
            )

    async def _republish_reported(self) -> None:
        while self._reported:
            self._reported = False
            await self._refresh_logging_failure(publish=True)

    async def stop_republishing(self) -> None:
        """Drop a refresh a report asked for, and ignore any report after it,
        made while the plugins shut down: they are going away."""
        self._republishing_stopped = True
        task, self._republishing = self._republishing, None
        self._reported = False
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def watch_health(
        self, interval_s: float = HEALTH_REFRESH_INTERVAL_S
    ) -> None:
        """Refresh health for as long as the server runs, so a plugin that
        recovers — or stops being able to serve — is followed without a
        restart."""
        while True:
            await asyncio.sleep(interval_s)
            await self._refresh_logging_failure()

    async def _refresh_logging_failure(self, *, publish: bool = False) -> None:
        try:
            await self.refresh_health(publish=publish)
        except Exception as e:
            # The type only: a plugin's exception text may carry a credential.
            logger.error("Module health check failed (%s)", type(e).__name__)

    def _scan_entry_points(self) -> Generator[tuple[str, type], None, None]:
        """Scan for installed plugins using entry points and yield classes derived from PluginBase."""

        try:
            eps = entry_points(group="kalinka.plugins")
        except Exception as e:
            logger.warning(f"Failed to load entry points: {e}")
            return

        for ep in eps:
            try:
                logger.debug(f"Loading entry point: {ep.name}")

                # Load the class from the entry point
                plugin_cls = ep.load()

                # Check if it's a subclass of PluginBase
                if isinstance(plugin_cls, type) and issubclass(plugin_cls, PluginBase):
                    # Check for required attributes
                    if hasattr(plugin_cls, "PLUGIN_ID"):
                        logger.info("Found plugin class: %s, name: %s", plugin_cls.PLUGIN_TYPE, plugin_cls.PLUGIN_ID)
                        yield (plugin_cls.PLUGIN_ID, plugin_cls)
                    else:
                        logger.warning(
                            f"Plugin class {ep.name} is missing required attribute: PLUGIN_ID"
                        )
                else:
                    logger.warning(
                        f"Entry point {ep.name} is not a subclass of PluginBase"
                    )

            except Exception as e:
                logger.error(f"Failed to load plugin {ep.name}: {e}", exc_info=True)

    def _build_module_config(
        self,
        plugin_name: str,
        plugin_class: type[PluginBase],
        overrides: MutableMapping[str, Any],
    ) -> ModuleConfig:
        """Instantiate a plugin's default config, then apply matching overrides.

        What the config then brings in line with them is kept as overrides
        too — the local sources an older app's music folders stand for — so
        it is not built afresh, under new ids, on every start.
        """
        config = plugin_class.CONFIG_MODEL()
        prefix = (
            "input_modules."
            if plugin_class.PLUGIN_TYPE == PluginType.INPUT_MODULE
            else "devices."
        ) + f"{plugin_name}."
        apply_overrides_with_prefix(config, overrides, prefix)
        written = [key[len(prefix):] for key in overrides if key.startswith(prefix)]
        for name, value in reconcile_config(config, written).items():
            store_override(overrides, prefix + name, value)
            self.overrides_dirty = True
            logger.info("Reconciled override %s%s", prefix, name)
        return config

    def _consume_one_shot_overrides(
        self,
        plugin_name: str,
        plugin_class: type[PluginBase],
        plugin_config: ModuleConfig,
        overrides: MutableMapping[str, Any],
        only_keys: set[str] | None = None,
    ) -> list[str]:
        """Reset any *armed* one-shot triggers for this plugin, persist-first,
        before its ``setup()`` runs. Returns the override keys durably consumed
        this time (empty if none were armed or a persist failure forced a
        disarm), so the caller can reset their *loaded* value once the plugin
        has acted (see ``_reset_consumed_one_shot_values``).

        A one-shot field (``json_schema_extra={"one_shot": True}``) is a "do X
        once" toggle, acted on when the plugin is next set up. We clear it from
        the overrides — on disk *first* — while leaving the armed value on
        ``plugin_config`` so the plugin acts this time. Because the reset is
        durable before the action, a crash/power-loss mid-action can't make it
        re-fire next boot. If the reset can't be persisted, we instead *disarm*
        the in-memory value and skip it, so an action never runs without a
        durable reset.
        """
        prefix = (
            "input_modules."
            if plugin_class.PLUGIN_TYPE == PluginType.INPUT_MODULE
            else "devices."
        ) + plugin_name + "."

        armed = find_one_shot_overrides(
            plugin_class.CONFIG_MODEL, prefix, plugin_config, overrides
        )
        if only_keys is not None:
            armed = [key for key in armed if key in only_keys]
        if not armed:
            return []

        armed_set = set(armed)
        cleared = {k: v for k, v in overrides.items() if k not in armed_set}

        if self.overrides_file is not None:
            try:
                # Persist the reset FIRST; only then does the plugin act.
                save_overrides(self.overrides_file, cleared)
            except OSError as exc:
                logger.error(
                    "Could not persist one-shot reset to %s; disarming %s for "
                    "now so the action doesn't run without a durable reset: %s",
                    self.overrides_file,
                    armed,
                    exc,
                )
                default_config = plugin_class.CONFIG_MODEL()
                for key in armed:
                    attrs = key[len(prefix):].split(".")
                    parent = plugin_config
                    try:
                        for part in attrs[:-1]:
                            parent = getattr(parent, part)
                        default_parent = default_config
                        for part in attrs[:-1]:
                            default_parent = getattr(default_parent, part)
                        setattr(
                            parent,
                            attrs[-1],
                            getattr(default_parent, attrs[-1]),
                        )
                    except (AttributeError, IndexError) as disarm_exc:
                        logger.error(
                            "Could not disarm one-shot '%s' after a persist "
                            "failure; it may still act this time: %s",
                            key,
                            disarm_exc,
                        )
                # Disarmed, not consumed: the override stays on disk for a retry
                # and the loaded value is already back to default, so there's
                # nothing for the caller to reset.
                return []

        # When there's no overrides file the reset only lives in memory
        # (tests); say so rather than implying durability.
        reset_kind = "reset persisted" if self.overrides_file else "reset in memory only"
        for key in armed:
            overrides.pop(key, None)
            logger.warning(
                "One-shot override '%s' armed — consuming it now; %s.",
                key,
                reset_kind,
            )
        return armed

    def consume_immediate_actions(
        self, prepared: PreparedPlugin, paths: set[str], overrides
    ) -> list[str]:
        """Persistently disarm explicitly immediate one-shots before their callback.

        Ordinary one-shots still wait for setup. A disabled/uninitialized
        plugin also keeps its actions for setup, when its dependencies exist.
        """
        if prepared.health_state == ModuleHealthState.DISABLED:
            return []
        config = prepared.plugin_context.config
        prefix = (
            (
                "input_modules."
                if prepared.plugin_class.PLUGIN_TYPE == PluginType.INPUT_MODULE
                else "devices."
            )
            + config.name
            + "."
        )
        keys = {
            prefix + path
            for path in paths
            if is_immediate_action_field(type(config), path.split("."))
        }
        return self._consume_one_shot_overrides(
            config.name, prepared.plugin_class, config, overrides, only_keys=keys
        )

    def finish_immediate_actions(
        self, prepared: PreparedPlugin, keys: list[str]
    ) -> None:
        self._reset_consumed_one_shot_values(
            prepared.plugin_context.config.name,
            prepared.plugin_class,
            prepared.plugin_context.config,
            keys,
        )

    def _reset_consumed_one_shot_values(
        self,
        plugin_name: str,
        plugin_class: type[PluginBase],
        plugin_config: ModuleConfig,
        consumed_keys: list[str],
    ) -> None:
        """Reset the *loaded* value of already-consumed one-shot triggers back
        to their field default, after the plugin has acted on them.

        ``_consume_one_shot_overrides`` clears the override from disk but leaves
        the armed value on ``plugin_config`` so the plugin can act. That live
        object is what ``GET /server/config`` reports, so without this reset the
        trigger reads as still-armed for the rest of the process — the UI shows
        it "on" until the plugin is next set up from the (now-clean)
        overrides. Clearing it here keeps the loaded value in step with disk.
        """
        if not consumed_keys:
            return
        prefix = (
            "input_modules."
            if plugin_class.PLUGIN_TYPE == PluginType.INPUT_MODULE
            else "devices."
        ) + plugin_name + "."
        default_config = plugin_class.CONFIG_MODEL()
        for key in consumed_keys:
            if not key.startswith(prefix):
                continue
            attrs = key[len(prefix):].split(".")
            try:
                parent = plugin_config
                default_parent = default_config
                for part in attrs[:-1]:
                    parent = getattr(parent, part)
                    default_parent = getattr(default_parent, part)
                setattr(parent, attrs[-1], getattr(default_parent, attrs[-1]))
            except (AttributeError, IndexError) as exc:
                logger.error(
                    "Could not reset consumed one-shot '%s' on the loaded "
                    "config; it may read as still-armed until it is next set up: %s",
                    key,
                    exc,
                )

    def _reconcile_consumed_overrides(
        self,
        plugin_name: str,
        plugin_class: type[PluginBase],
        plugin_config: ModuleConfig,
        overrides: MutableMapping[str, Any],
    ) -> int:
        """Sync the overrides dict with any mutations the plugin's setup
        applied to its in-memory config.

        Plugins are free to mutate fields on ``context.config`` during
        ``setup()`` — for example, a "do X on next start" toggle that
        clears itself after firing. Without this reconciliation those
        mutations would only live in memory: the override loaded from
        disk would re-fire on the next boot. Compare each override key
        targeting this plugin against the current in-memory value;
        update the dict to match, dropping keys whose value reverted
        to the type default. Returns the number of override entries
        added, modified, or removed so the caller can decide whether
        to persist the file.
        """
        prefix = (
            "input_modules."
            if plugin_class.PLUGIN_TYPE == PluginType.INPUT_MODULE
            else "devices."
        ) + plugin_name + "."

        default_config = plugin_class.CONFIG_MODEL()

        def _read(model: ModuleConfig, attrs: list[str]) -> Any:
            current: Any = model
            for part in attrs:
                current = getattr(current, part)
            return current

        changed = 0
        for key in list(overrides.keys()):
            if not key.startswith(prefix):
                continue
            attrs = key[len(prefix):].split(".")
            # One-shot triggers have their own lifecycle
            # (_consume_one_shot_overrides). Never reconcile them here: a
            # transient persist failure leaves the trigger armed on disk for a
            # retry, and reconcile must not drop it just because the plugin
            # disarmed the in-memory value.
            if is_one_shot_field(plugin_class.CONFIG_MODEL, attrs):
                continue
            try:
                current = to_override_value(_read(plugin_config, attrs))
                default = to_override_value(_read(default_config, attrs))
            except (AttributeError, IndexError, TypeError, ValueError):
                # The override targets a field that no longer exists or
                # is unreachable on the current model. Leave it alone —
                # apply_overrides_with_prefix already logged a warning
                # and skipped it; preserving the entry lets a future
                # schema revival pick it back up.
                continue
            stored = overrides[key]
            if current == stored:
                continue
            if current == default:
                del overrides[key]
            else:
                overrides[key] = current
            changed += 1
            dropped = " (dropped, matches default)" if current == default else ""
            if is_private_path(plugin_class.CONFIG_MODEL, attrs):
                logger.info("Reconciled override %s%s", key, dropped)
            else:
                logger.info(
                    "Reconciled override %s: %s → %s%s",
                    key,
                    loggable(stored),
                    loggable(current),
                    dropped,
                )
        return changed

    def _prepare_entry(
        self,
        plugin_name: str,
        plugin_class: type[PluginBase],
        overrides: MutableMapping[str, Any],
    ) -> dict[str, Any]:
        """Phase 1 of setting a plugin up, sequential and never awaiting:
        its config built from the overrides, armed one-shot triggers
        consumed before it can act on them, its context made. Touching
        ``overrides`` here, single-threaded, keeps the shared mapping
        race-free."""
        entry: dict[str, Any] = {
            "name": plugin_name,
            "class": plugin_class,
            "config": None,
            "context": None,
            "error": plugin_sdk_mismatch(plugin_class, SDK_VERSION),
            "consumed_one_shot": [],
        }
        if entry["error"]:
            logger.error(
                "Not setting up plugin %s: %s", plugin_name, entry["error"]
            )
        try:
            config = self._build_module_config(
                plugin_name, plugin_class, overrides
            )
            entry["config"] = config
            # Reset armed one-shot triggers on disk *before* the plugin
            # acts, leaving the armed value on ``config`` for this setup.
            # Only when the module will actually run (setup() is skipped
            # for disabled modules and for ones the SDK rules out) —
            # otherwise the trigger waits, armed, until the module runs
            # rather than being silently lost.
            if not entry["error"] and getattr(config, "enabled", True):
                entry["consumed_one_shot"] = self._consume_one_shot_overrides(
                    plugin_name, plugin_class, config, overrides
                )
            entry["context"] = self._make_plugin_context(
                plugin_name, plugin_class, config
            )
        except Exception as e:
            logger.error(
                f"Failed to prepare plugin {plugin_name}: {e}", exc_info=True
            )
            entry["error"] = entry["error"] or str(e)
        return entry

    @staticmethod
    async def _run_setup(entry: dict[str, Any]) -> PreparedPlugin | None:
        """Phase 2: the slow ``setup()`` call, skipped for an entry phase 1
        already failed."""
        if entry["context"] is None or entry["error"]:
            return None
        return await PreparedPlugin.setup(entry["class"], entry["context"])

    def _fold_result(
        self,
        entry: dict[str, Any],
        result: PreparedPlugin | BaseException | None,
        overrides: MutableMapping[str, Any],
    ) -> PreparedPlugin | None:
        """Phase 3, sequential: the outcome as a PreparedPlugin, ERROR when
        setup failed, and the overrides reconciled with what setup changed.
        None only when not even a config and context could be built."""
        plugin_name = entry["name"]
        prepared_module: PreparedPlugin | None = None

        if isinstance(result, BaseException):
            # The type only: a setting just saved may be in its text.
            logger.error(
                "Failed to set up plugin %s (%s)", plugin_name, type(result).__name__
            )
            entry["error"] = str(result)
        elif result is not None:
            prepared_module = result

        # Create a PreparedPlugin with error state even if setup failed,
        # as long as we got far enough to have a config + context.
        if (
            prepared_module is None
            and entry["config"] is not None
            and entry["context"] is not None
        ):
            prepared_module = PreparedPlugin(
                plugin_class=entry["class"],
                plugin_instance=None,
                health_state=ModuleHealthState.ERROR,
                plugin_context=entry["context"],
                interface=None,
                error_message=entry["error"],
            )

        # Reconcile overrides regardless of READY/ERROR state: a
        # plugin that crashed midway through setup may still have
        # consumed an override before crashing (e.g. localfiles
        # purges the DB before raising) and we don't want that
        # consumption to repeat on every restart.
        if entry["config"] is not None:
            changed = self._reconcile_consumed_overrides(
                plugin_name, entry["class"], entry["config"], overrides
            )
            if changed:
                self.overrides_dirty = True
            # The plugin has now acted on any armed one-shot trigger; reset
            # its loaded value to default so GET /server/config reflects the
            # disarmed state immediately, matching the already-cleared disk
            # override instead of echoing the armed value until it is next set up.
            self._reset_consumed_one_shot_values(
                plugin_name,
                entry["class"],
                entry["config"],
                entry.get("consumed_one_shot") or [],
            )
        return prepared_module

    async def prepare_one(
        self,
        plugin_name: str,
        plugin_class: type[PluginBase],
        overrides: MutableMapping[str, Any],
    ) -> PreparedPlugin | None:
        """Set one plugin up while the server runs, exactly as the boot scan
        would: config from the overrides, one-shots consumed, ``setup()``
        run, what it changed reconciled back into ``overrides``.

        @return The plugin as setup left it, ERROR included; None when not
            even its config could be built.
        @note Sets ``overrides_dirty`` as the boot scan does; the caller
            persists the overrides.
        """
        entry = self._prepare_entry(plugin_name, plugin_class, overrides)
        try:
            result: PreparedPlugin | BaseException | None = await self._run_setup(
                entry
            )
        except Exception as e:  # noqa: BLE001 — setup's failure is the plugin's state
            result = e
        return self._fold_result(entry, result, overrides)

    def flush_overrides(self, overrides: Mapping[str, Any]) -> None:
        """Persist ``overrides`` if a plugin's setup changed them — reconciled
        fields that came from the file, so what is loaded diverges from disk.
        One-shot triggers are not this: they are reset on disk before setup."""
        if not self.overrides_dirty or self.overrides_file is None:
            return
        try:
            save_overrides(self.overrides_file, overrides)
            self.overrides_dirty = False
            logger.info("Persisted reconciled overrides to %s", self.overrides_file)
        except OSError as exc:
            logger.error(
                "Could not persist overrides to %s: %s", self.overrides_file, exc
            )

    async def _scan_and_setup_plugins_from_entry_points(
        self,
        overrides: MutableMapping[str, Any],
    ) -> list[tuple[str, PreparedPlugin]]:
        """Scan for installed plugins and set them up, overlapping the slow
        ``setup()`` calls so startup is gated by the slowest plugin rather than
        the sum of all of them.

        A plugin's ``setup()`` can block for many seconds (a network login, a
        web-bundle download, spawning subprocesses). Awaiting them one after
        another serialises every plugin behind the slowest one and delays the
        server from accepting connections, so the ``setup()`` calls are fanned
        out with ``asyncio.gather``.

        The override-mutating work stays sequential to avoid races on the
        shared ``overrides`` mapping and its on-disk persistence: per-plugin
        config building and one-shot consumption run *before* the fan-out, and
        reconciliation runs *after* it. Plugins are returned in entry-point
        order regardless of which finished first, so the default-module choice
        (first enabled) stays deterministic.
        """
        prepared: list[dict[str, Any]] = []
        for plugin_name, plugin_class in self._scan_entry_points():
            logger.info(f"Found plugin: {plugin_name}")
            prepared.append(self._prepare_entry(plugin_name, plugin_class, overrides))

        results = await asyncio.gather(
            *(self._run_setup(entry) for entry in prepared),
            return_exceptions=True,
        )

        out: list[tuple[str, PreparedPlugin]] = []
        for entry, result in zip(prepared, results):
            prepared_module = self._fold_result(entry, result, overrides)
            if prepared_module is not None:
                out.append((entry["name"], prepared_module))
        return out

    def _make_plugin_context(
        self,
        name: str,
        plugin_class: type[PluginBase],
        config: ModuleConfig,
    ) -> InputPluginContext | OutputDevicePluginContext:
        """Create a PluginContext instance."""
        if self.player_context is None:
            raise ValueError("PlayerContext is not set in PreparedModuleCollection")

        match plugin_class.PLUGIN_TYPE:
            case PluginType.INPUT_MODULE:
                direct_playback_for = self.player_context.direct_playback_for
                external_playback_for = self.player_context.external_playback_for
                return InputPluginContext(
                    playqueue=self.player_context.playqueue,
                    listener=ScopedListener(self.player_context.playqueue_eventbus, name),  # type: ignore[arg-type]
                    logger=logging.getLogger(name),
                    plugin_id=name,
                    sdk_version=SDK_VERSION,
                    config=config,
                    embedder=self.player_context.embedder,
                    transcoder=self.player_context.transcoder,
                    report_state_changed=self.report_state_changed,
                    server_name=self.player_context.server_name,
                    receiver_changed=lambda: (
                        self.player_context.receiver_changed(name)
                        if self.player_context.receiver_changed else None
                    ),
                    direct_playback=(
                        direct_playback_for(name) if direct_playback_for else None
                    ),
                    external_playback=(
                        external_playback_for(name) if external_playback_for else None
                    ),
                    live_audio=(
                        self.player_context.live_audio.for_plugin(name)
                        if self.player_context.live_audio
                        else None
                    ),
                )
            case PluginType.OUTPUT_DEVICE:
                router = self.player_context.device_router
                emitter = router.emitter_for(name) if router else None
                listener = (
                    router.listener_for(name, self.player_context.playqueue_eventbus)
                    if router
                    else None
                )
                return OutputDevicePluginContext(
                    listener=listener or self.player_context.playqueue_eventbus,  # type: ignore[arg-type]
                    emitter=emitter or self.player_context.ext_device_eventbus,  # type: ignore[arg-type]
                    logger=logging.getLogger(name),
                    plugin_id=name,
                    sdk_version=SDK_VERSION,
                    config=config,
                    embedder=self.player_context.embedder,
                    transcoder=self.player_context.transcoder,
                    report_state_changed=self.report_state_changed,
                )
            case _:
                raise ValueError(
                    f"Unsupported plugin type: {plugin_class.PLUGIN_TYPE}"
                )

    async def _setup_renderer_output_device(
        self,
        devices: dict[str, PreparedPlugin],
        overrides: MutableMapping[str, Any],
        renderer_registry: RendererRegistry,
        renderer_sessions: SessionPool,
    ) -> dict[str, PreparedPlugin]:
        """Register the built-in renderer volume device.

        Always registered: it is what controls every renderer that has not been
        delegated to another module, so an enabled MusicCast no longer displaces
        it — the two coexist and :class:`OutputDeviceRouter` picks per renderer.
        Its own ``enabled`` flag gates setup: disabled ⇒ no interface ⇒ no
        volume control surfaced to clients. It's built-in (not entry-point)
        because only the server can hand it the renderer services — injected
        via ``bind``.
        """
        if self.player_context is None:
            return devices

        config = self._build_module_config(
            "kalinka-renderer", RendererOutputPlugin, overrides
        )
        context = self._make_plugin_context(
            "kalinka-renderer", RendererOutputPlugin, config
        )

        if not getattr(config, "enabled", True):
            prepared = PreparedPlugin(
                plugin_class=RendererOutputPlugin,
                plugin_instance=None,
                health_state=ModuleHealthState.DISABLED,
                plugin_context=context,
                interface=None,
            )
            return {"kalinka-renderer": prepared, **devices}

        plugin = RendererOutputPlugin()
        plugin.bind(renderer_registry, renderer_sessions)
        try:
            await plugin.setup(context)
            prepared = PreparedPlugin(
                plugin_class=RendererOutputPlugin,
                plugin_instance=plugin,
                health_state=ModuleHealthState.READY,
                plugin_context=context,
                interface=plugin.get_interface(),
            )
        except Exception as e:
            logger.error(
                "Failed to set up renderer volume device: %s", e, exc_info=True
            )
            prepared = PreparedPlugin(
                plugin_class=RendererOutputPlugin,
                plugin_instance=None,
                health_state=ModuleHealthState.ERROR,
                plugin_context=context,
                interface=None,
                error_message=str(e),
            )
        return {"kalinka-renderer": prepared, **devices}

    async def scan_and_setup_plugins(
        self,
        player_context: PlayerContext,
        overrides: MutableMapping[str, Any],
        renderer_registry: RendererRegistry,
        renderer_sessions: SessionPool,
        overrides_file: str | None = None,
    ):
        """Scan for input modules from both entry points and legacy filesystem locations."""

        # First, scan for input modules using entry points
        self.player_context = player_context
        self.overrides_dirty = False
        self.overrides_file = overrides_file
        input_modules = {}
        devices = {}
        for (
            plugin_name,
            prepared_plugin,
        ) in await self._scan_and_setup_plugins_from_entry_points(overrides):
            plugin_type = prepared_plugin.plugin_class.PLUGIN_TYPE
            if plugin_type == PluginType.INPUT_MODULE:
                input_modules[plugin_name] = prepared_plugin
            elif plugin_type == PluginType.OUTPUT_DEVICE:
                devices[plugin_name] = prepared_plugin

        self.prepared_input_modules = {**input_modules}

        devices = await self._setup_renderer_output_device(
            devices,
            overrides,
            renderer_registry,
            renderer_sessions,
        )
        self.prepared_devices = {**devices}
        await self.refresh_health()
        if player_context.device_router is not None:
            await player_context.device_router.resync()


def volume_control_modules(devices: Mapping[str, PreparedPlugin]) -> list[str]:
    """Device modules a renderer's volume can be delegated to: enabled, live,
    and able to set volume. The renderer controlling its own volume is the
    absent mapping, so its own module is never a candidate."""
    return [
        name
        for name, prepared in devices.items()
        if name != RendererOutputPlugin.PLUGIN_ID
        and prepared.set_up
        and isinstance(prepared.interface, ExternalOutputDevice)
        and SupportedFunction.SET_VOLUME in prepared.interface.supported_functions()
    ]


modules = PreparedModuleCollection()


async def setup(
    config: KalinkaConfig,
    overrides: MutableMapping[str, Any],
    renderer_registry: RendererRegistry,
    renderer_prefs: RendererPreferences,
    renderer_sessions: SessionPool,
    output_capabilities: OutputCapabilityTracker,
    transcoder: TranscoderClient,
    overrides_file: str | None = None,
) -> PlayerContext:
    """Setup the player components.

    ``overrides`` is the user-set config map (loaded from the overrides
    file); only entries whose keys begin with ``input_modules.<name>.``
    or ``devices.<name>.`` will be applied to plugin configs. The dict
    is mutated in place when a plugin's setup consumes one of its
    overrides — callers inspect ``modules.overrides_dirty`` afterwards
    to decide whether to re-persist.
    """

    playqueue_eventbus=EventBus[PlayQueueState, PlayQueueEventType, PlayQueueEvent](  # type: ignore[type-var]
            initial_state=PlayQueueState(
                playback_state=PlaybackState(),
                track_list=[],
                playback_mode=PlaybackMode(
                    shuffle=False, repeat_single=False, repeat_all=False
                ),
            )
        )

    device_eventbus = EventBus[ExtDeviceState, ExtDeviceEventType, ExtDeviceEvent](  # type: ignore[type-var]
        initial_state=ExtDeviceState(
            power_on=False, volume=DeviceVolume(supported=False)
        )
    )

    # Create core components
    arbiter = PlaybackArbiter(playqueue_eventbus)
    repackaged = RepackagedSources(modules.set_up_input_module)
    transcoded = TranscodedSources(
        transcoder, renderer_prefs.transcoding, modules.set_up_input_module
    )
    player_context = PlayerContext(
        playqueue_eventbus=playqueue_eventbus,
        playqueue=PlayQueueImpl(
            config,
            playqueue_eventbus,
            renderer_registry,
            renderer_sessions,
            sources=ModuleTrackSources(modules.set_up_input_module),
            arbiter=arbiter,
            repackaged=repackaged,
            transcoded=transcoded,
        ),
        ext_device_eventbus=device_eventbus,
        embedder=SharedTextEmbedder(
            config.embedding.model_dir,
            config.embedding.model_url or None,
            # Pre-SDK-1.2 releases stored the model in the Jamendo plugin's
            # private directory; migrate instead of re-downloading ~90 MB.
            legacy_dirs=[os.path.join(paths.state_dir(), "jamendo", "minilm")],
        ),
        )

    player_context.server_name = lambda: config.server.service_name
    # Built before the plugin scan: each device plugin is handed an emitter
    # that only reaches clients while that plugin owns the active renderer.
    player_context.device_router = OutputDeviceRouter(
        renderer_registry,
        renderer_prefs,
        lambda: modules.prepared_devices,
        device_eventbus,
    )
    player_context.playback_arbiter = arbiter
    player_context.external_playback_for = lambda plugin_id: ExternalPlaybackService(
        plugin_id, arbiter, renderer_registry, player_context.device_router
    )
    player_context.live_audio = LiveAudioRegistry()
    player_context.repackaged = repackaged
    player_context.transcoder = transcoder
    player_context.transcoded = transcoded
    player_context.direct_playback_for = lambda plugin_id: DirectPlaybackService(
        plugin_id,
        config=config,
        registry=renderer_registry,
        capabilities=output_capabilities,
        pool=renderer_sessions,
        arbiter=arbiter,
        device_router=lambda: player_context.device_router,
        device_events=device_eventbus,
        live_audio=player_context.live_audio,
        repackaged=repackaged,
        transcoded=transcoded,
    )

    # Scan and setup plugins
    await modules.scan_and_setup_plugins(
        player_context,
        overrides,
        renderer_registry,
        renderer_sessions,
        overrides_file,
    )

    logger.info("Input modules found: %s", list(modules.prepared_input_modules.keys()))
    logger.info("Output devices found: %s", list(modules.prepared_devices.keys()))

    return player_context


async def shutdown_modules(modules: dict[str, PreparedPlugin]):
    """Shutdown all modules."""
    for module_name, prepared_module in modules.items():
        logger.info(f"Shutting down module: {module_name}")
        if prepared_module.plugin_instance is not None:
            try:
                await prepared_module.plugin_instance.shutdown()
            except Exception as e:
                logger.error(f"Error shutting down module {module_name}: {e}")
        else:
            logger.info(f"Module {module_name} was not initialized, skipping shutdown.")


async def shutdown():
    """Shutdown all plugin modules."""
    global modules

    await modules.stop_republishing()
    await shutdown_modules(modules.prepared_input_modules)
    await shutdown_modules(modules.prepared_devices)
