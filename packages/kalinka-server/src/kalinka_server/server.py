import asyncio
import json
import logging
import mimetypes
import os
import sys
from contextlib import asynccontextmanager, nullcontext, suppress
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from fastapi import (
    Body,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
)
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.staticfiles import StaticFiles

from kalinka_plugin_sdk.datamodel import (
    EntityId,
    PlaybackControl,
    PlaybackState,
    PlayerStateEnum,
)
from kalinka_plugin_sdk.ext_device import DeviceVolume
from kalinka_plugin_sdk.ext_device_events import ExtDeviceEventType
from kalinka_plugin_sdk.inputmodule import InputModule
from kalinka_plugin_sdk.events import (
    CurrentRendererChangedEvent,
    ModuleDescriptor,
    ModulesChangedEvent,
    ModulesSnapshot,
    PlayQueueEventType,
    RenderersChangedEvent,
)
from kalinka_plugin_sdk import paths
from kalinka_plugin_sdk.storage import LibraryAdopter, StorageBacked, VolumeState

from .config_model import KalinkaConfig, NfsMount
from .config_route import register_config_routes
from .config_schema_processor import (
    build_presentation,
    module_icon,
    readonly_paths,
    restart_paths,
)
from .catalog_art_service import CatalogArtService
from .browse_route import register_browse_routes
from .browse_source import (
    BrowseSource,
    BrowseSourceRegistry,
    RegisteredSource,
    root_preview_of,
)
from .collections.route import register_collection_routes
from .collections.source import CollectionsSource
from .collections.store import CollectionStore
from .drives.folders import ServerFolders
from .drives.fsio import DriveIO
from .drives.module import DrivesModule
from .storage.device_routes import register_device_routes, saving_through
from .storage.devices import StorageDevices
from .storage.manager import Adopter, StorageManager
from .storage.nfs_discovery import NfsDiscovery
from .storage.routes import register_storage_routes
from .storage.smb_routes import register_network_routes
from .config_secrets import secret_values
from .content_route import register_content_route
from .live_audio import register_live_audio_route
from .repackaged_sources import register_repackaged_route
from .demo_mode import (
    DEMO_QUEUE,
    DemoReadOnlyGate,
    DemoWriteThrottle,
    page_banners,
)
from .demo_renderer import DemoRenderer
from .log_export_route import register_log_export_routes
from .log_export_service import ExportManager
from .log_sources import FileCatalog, JournalCatalog
from .logging_setup import stream_is_journal
from .level_meter import LevelRelay
from .playback_events import PlaybackEventRelay
from .queue_add import NO_TRACKS, tracks_for
from .queue_limit import QUEUE
from .release_notes import ReleaseNotes
from .search_route import register_search_routes
from .source_errors import register_source_errors
from .upgrade_route import register_upgrade_routes
from .suggestions import SuggestionEngine, SuggestionList
from .favorite_route import register_favorite_routes
from .merge_utils import k_way_merge_browse_items
from .dynamic_field_registry import build_dynamic_field_registry
from .plugin_lifecycle import PluginLifecycle
from .options_registry import OptionsRegistry, register_plugin_options
from .web_ui import CrossOriginIsolationMiddleware, WebUiStaticFiles
from .optional_packages_registry import (
    InstallHistory,
    Installability,
    build_catalog as build_optional_packages_catalog,
    build_registry as build_optional_packages_registry,
    queue_required_packages,
)
from .player_setup import (
    modules,
    setup,
    shutdown,
    ModuleHealthState,
    volume_control_modules,
)
from .keep_playing import SETTING as KEEP_PLAYING, KeepPlayingController
from .internal_modules import internal_modules
from .module_capabilities import capabilities_of
from .module_artwork import forget_assets, module_icons, register_module_icon_routes
from .service_discovery import ServiceDiscovery
from .receiver_control import ReceiverRegistry, register_receiver_routes
from . import update_check
from .version import get_rest_api_version, get_version
from .state_keeper import save_state, restore_state
from .queue_ws_handler import (
    handle_websocket_connection as handle_queue_websocket_connection,
)
from .device_ws_handler import (
    handle_websocket_connection as handle_device_websocket_connection,
)
from .renderer_link import RendererLink
from .renderer_ws_handler import handle_renderer_connection
from .transcoder_client import TranscoderClient
from .transcoder_section import TranscoderSection
from .dsd_settings_carry_over import DsdSettingsCarryOver
from .dsp_profiles import DspProfiles, RewImport
from .renderer_config import RendererConfigService
from .output_capabilities import OutputCapabilityTracker
from .stream_state import to_stream_id
from .renderer_core_settings import (
    DEVICE_MODULE_PATH,
    RENDERER_ITSELF,
    CoreRendererSettings,
)
from .replaygain import ReplayGainController
from .local_renderer_settings import LocalRendererSettings
from .renderer_prefs import RendererPreferences
from .playqueue import ResumePoint
from .renderer_registry import RendererRegistry, RendererUnavailable
from .renderer_sessions import (
    PlaybackSession,
    RendererBusy,
    SessionNotActive,
    SessionOpenFailed,
    SessionPool,
)
from .renderer_upgrade import RendererUpgradeService
from .renderer_test_tone import (
    TONE_DIR,
    TONE_MOUNT_NAME,
    TONE_ROUTE,
    TonePlayer,
    tone_channel,
    tone_filename,
    tone_url,
)
from .server_identity import get_server_id
from .box_power_off import BoxPowerOffTimer, register_power_off_timer_route
from .plugin_management.inventory import (
    CAPABILITIES as PLUGIN_MANAGEMENT_CAPABILITIES,
    PluginInventory,
)
from .plugin_management.route import register_plugin_routes
from .plugin_management.catalog import PublicCatalog
from .plugin_management.compatibility import CatalogCompatibility
from .plugin_management.operations import PluginOperations, installation_supported


@asynccontextmanager
async def lifespan(app: FastAPI):
    sd = None
    try:
        await app.state.collections.open()
        app.state.log_export.open()

        sd = ServiceDiscovery(app.state.config, bind_host=app.state.bind_host)
        app.state.service_discovery = sd
        await sd.register_service()

        # Initialize internal modules (device automation, etc.)
        await internal_modules.initialize(
            app.state.config,
            app.state.player_context,
            app.state.device_router,
            module_for=modules.enabled_input_module,
            queue_limit=lambda: DEMO_QUEUE if app.state.config.server.demo_mode else QUEUE,
            queue_adding=app.state.queue_adding,
        )
        app.state.device_router_task = asyncio.create_task(
            app.state.device_router.monitor()
        )

        await app.state.replaygain.start()
        await restore_state(app.state.player_context.playqueue)
        await app.state.player_context.playqueue.__aenter__()
        if app.state.demo_renderer is not None:
            app.state.demo_renderer.connect()

        app.state.box_power_off_task = asyncio.create_task(
            app.state.box_power_off_timer.run(app.state.player_context.playqueue_eventbus)
        )

        await app.state.storage.start()

        # Public metadata browsing is independent of signed update authorization.
        # Do not block startup or GET requests on an upstream network fetch.
        app.state.plugin_catalog_task = asyncio.create_task(
            app.state.plugin_catalog.run()
        )
        # Waits for the catalog the first fetch brings.
        app.state.plugin_operations.resume()
        yield

    except Exception as e:
        logger.error(f"Error: {e}")

    finally:
        logger.info("Shutting down...")
        receivers = getattr(app.state, "receivers", None)
        if receivers is not None:
            await receivers.close()
        # These loops run forever by design; cancel them and swallow the result.
        for attr in (
            "device_router_task",
            "box_power_off_task",
            "module_health_task",
            "suggestions_task",
            "catalog_art_task",
            "update_check_task",
            "upgrade_task",
            "plugin_catalog_task",
            "package_queue_task",
        ):
            task = getattr(app.state, attr, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    # A crashed loop must not derail the rest of shutdown.
                    pass
        art = getattr(app.state, "catalog_art", None)
        if art is not None:
            await art.close()
        collections = getattr(app.state, "collections", None)
        if collections is not None:
            await collections.close()
        log_export = getattr(app.state, "log_export", None)
        if log_export is not None:
            await log_export.close()
        # A plugin playing outside the queue is told before its session goes.
        arbiter = app.state.player_context.playback_arbiter
        if arbiter is not None:
            await arbiter.shutdown()
        replaygain = getattr(app.state, "replaygain", None)
        if replaygain is not None:
            await replaygain.shutdown()
        # Finalize sessions and fire their close callbacks. uvicorn has already
        # closed the renderer sockets by now, so the renderer itself only
        # learns the session is gone from the STALE reconciliation at its next
        # Hello.
        test_tone = getattr(app.state, "test_tone", None)
        if test_tone is not None:
            await test_tone.shutdown()
        renderer_sessions = getattr(app.state, "renderer_sessions", None)
        if renderer_sessions is not None:
            await renderer_sessions.shutdown()
        demo_renderer = getattr(app.state, "demo_renderer", None)
        if demo_renderer is not None:
            await demo_renderer.shutdown()
        local_renderer = getattr(app.state, "local_renderer", None)
        if local_renderer is not None:
            await local_renderer.shutdown()
        renderer_registry = getattr(app.state, "renderer_registry", None)
        if renderer_registry is not None:
            await renderer_registry.shutdown()
        transcoder = getattr(app.state, "transcoder", None)
        if transcoder is not None:
            await transcoder.shutdown()
        if sd is not None:
            await sd.unregister_service()

        # Shutdown internal modules first
        await internal_modules.shutdown()
        storage = getattr(app.state, "storage", None)
        if storage is not None:
            await storage.stop()
        nfs_discovery = getattr(app.state, "nfs_discovery", None)
        if nfs_discovery is not None:
            nfs_discovery.close()
        drives = getattr(app.state, "drives", None)
        if drives is not None:
            drives.close()
        drive_io = getattr(app.state, "drive_io", None)
        if drive_io is not None:
            drive_io.close()

        # Then shutdown plugins, including the built-in renderer volume device.
        await shutdown()
        if app.state.player_context.live_audio is not None:
            app.state.player_context.live_audio.close()
        if app.state.player_context.repackaged is not None:
            await app.state.player_context.repackaged.close()
        if app.state.player_context.transcoded is not None:
            await app.state.player_context.transcoded.close()

        app.state.player_context.playqueue_eventbus.close()
        await save_state(app.state.player_context.playqueue_eventbus)
        await app.state.player_context.playqueue.__aexit__(None, None, None)


logger = logging.getLogger(__name__.split(".")[-1])

SourceType = Query(..., description="Name of the input module")


def parse_entity_id(id: str) -> EntityId:
    """Dependency to parse entity ID from string."""
    try:
        return EntityId.from_string(id)
    except (ValueError, Exception) as e:
        logger.error(f"Failed to parse entity ID '{id}': {str(e)}")
        raise HTTPException(
            status_code=400, detail=f"Invalid entity ID format: {str(e)}"
        )


_browse_registry: Optional[BrowseSourceRegistry] = None


def browse_registry() -> BrowseSourceRegistry:
    """Every source a read request may reach. Built once the plugins are
    scanned, so nothing routes before there is something to route to."""
    if _browse_registry is None:
        raise HTTPException(status_code=500, detail="No browse sources available")
    return _browse_registry


def browse_source_from_id(entity_id: str | EntityId) -> BrowseSource:
    """The source that answers for `entity_id`, whether a plugin provides it
    or the server does."""
    parsed = (
        EntityId.from_string(entity_id) if isinstance(entity_id, str) else entity_id
    )
    entry = browse_registry().get(parsed.source)
    if entry is None:
        raise HTTPException(
            status_code=404, detail=f"Source '{parsed.source}' is not available"
        )
    return entry.source


def _named_sources(sources: str) -> List[str]:
    """The names a ``sources`` parameter holds, refusing one that names none.

    A blank value used to fall through to "every source", which is how a
    client could still ask for the merged listing that per-source routes
    exist to replace — and a blank segment is a client that built its
    parameter wrong, not a source.
    """
    names = [name.strip() for name in sources.split(",")]
    if any(not name for name in names):
        raise HTTPException(
            status_code=422, detail="`sources` must name at least one source"
        )
    return names


def extract_browse_sources(sources: Optional[str]) -> List[BrowseSource]:
    """The browse sources named by `sources`, or every one of them when it is
    absent altogether.

    A name nobody knows is refused rather than dropped: a listing assembled
    from the sources that happened to be recognised looks complete and is
    not, which is the thing the per-source routes exist to avoid.
    """
    entries = browse_registry().entries()
    if sources is None:
        return [entry.source for entry in entries]

    wanted = _named_sources(sources)
    by_name = {entry.name: entry.source for entry in entries}
    unknown = [name for name in wanted if name not in by_name]
    if unknown:
        raise HTTPException(
            status_code=404,
            detail=f"No such source: {', '.join(unknown)}",
        )
    return [by_name[name] for name in wanted]


def _restarting(name: str) -> HTTPException:
    """The module is being set up again: a renderer retries a 5xx, a client
    asks again."""
    return HTTPException(
        status_code=503,
        detail=f"Input module '{name}' is restarting",
        headers={"Retry-After": "5"},
    )


def _refuse_unmounted(name: str) -> None:
    prepared = modules.prepared_input_modules.get(name)
    if prepared is not None and not prepared.mounted:
        raise _restarting(name)


def input_module(name: str) -> InputModule:
    """Get the currently active input module."""
    if not modules.prepared_input_modules:
        raise HTTPException(status_code=500, detail="No input modules available")

    if name not in modules.prepared_input_modules:
        raise HTTPException(status_code=404, detail=f"Input module '{name}' not found")
    _refuse_unmounted(name)

    interface = modules.prepared_input_modules[name].interface
    if isinstance(interface, InputModule):
        return interface

    raise HTTPException(
        status_code=500,
        detail="Input module interface is not initialized or of wrong type",
    )


def enabled_input_module(name: str) -> InputModule:
    """The input module `name`, provided the user has it enabled.

    Content from a module that is disabled — or was never installed — is absent
    rather than a server fault, so neither may reach the 500 `input_module`
    raises for an interface that has been torn down.
    """
    module = modules.enabled_input_module(name)
    if module is not None:
        return module
    _refuse_unmounted(name)
    if name not in modules.enabled_input_modules:
        raise HTTPException(
            status_code=404, detail=f"Input module '{name}' is not available"
        )
    return input_module(name)


def set_up_input_module(name: str) -> InputModule:
    """The input module `name` while it is set up, whatever its health says
    now, so a stream it is serving is not cut off by a passing error."""
    module = modules.set_up_input_module(name)
    if module is None:
        _refuse_unmounted(name)
        raise HTTPException(
            status_code=404, detail=f"Input module '{name}' is not available"
        )
    return module


def input_module_from_id(entity_id: str | EntityId) -> InputModule:
    """Get the input module based on the entity ID."""
    if isinstance(entity_id, str):
        entityId = EntityId.from_string(entity_id)
    else:
        entityId = entity_id

    source = entityId.source
    if source not in modules.prepared_input_modules:
        raise HTTPException(
            status_code=404, detail=f"Input module '{source}' not found"
        )
    _refuse_unmounted(source)

    if source not in modules.enabled_input_modules:
        raise HTTPException(
            status_code=404, detail=f"Input module '{source}' is disabled"
        )

    interface = modules.prepared_input_modules[source].interface
    if isinstance(interface, InputModule):
        return interface

    raise HTTPException(
        status_code=500,
        detail="Input module interface is not initialized or of wrong type",
    )


def default_input_module() -> InputModule:
    """Get the default input module."""
    if not modules.prepared_input_modules:
        raise HTTPException(status_code=500, detail="No input modules available")

    default_module = modules.prepared_input_modules[
        next(iter(modules.enabled_input_modules))
    ]

    if isinstance(default_module.interface, InputModule):
        return default_module.interface

    raise HTTPException(
        status_code=500,
        detail="Default input module interface is not initialized or of wrong type",
    )


def extract_modules(sources: Optional[str]) -> List[InputModule]:
    """The input modules named by `sources`, or every enabled one when it is
    absent altogether."""
    if sources is None:
        return [
            module.interface
            for module_name, module in modules.prepared_input_modules.items()
            if module_name in modules.enabled_input_modules
            and isinstance(module.interface, InputModule)
        ]

    sources_split = _named_sources(sources)
    input_modules: list[InputModule] = []
    for source in sources_split:
        # Named explicitly or not, a disabled module is not one to reach:
        # asking for it by name is how the check used to be skipped.
        if source in modules.enabled_input_modules:
            interface = modules.prepared_input_modules[source].interface
            if isinstance(interface, InputModule):
                input_modules.append(interface)

    if not input_modules and not _all_browsable(sources_split):
        raise HTTPException(status_code=404, detail="No matching input modules found")

    return input_modules


def _all_browsable(names: Sequence[str]) -> bool:
    """True when every name is a source the server knows.

    A source that browses but streams nothing — collections — has no leg in
    suggestions or favourites, so asking for it there is an empty answer
    rather than a missing module.
    """
    registry = _browse_registry
    if registry is None:
        return False
    return all(registry.get(name) is not None for name in names)


async def create_app(
    overrides_file: str,
    config: KalinkaConfig,
    overrides: Dict[str, Any],
    *,
    bind_host: str | None = None,
):
    app = FastAPI(lifespan=lifespan)
    register_source_errors(app)
    # The gate is added last so it runs first: a refused change costs no token.
    app.add_middleware(
        DemoWriteThrottle, enabled=lambda: app.state.config.server.demo_mode
    )
    app.add_middleware(
        DemoReadOnlyGate, enabled=lambda: app.state.config.server.demo_mode
    )
    # Outermost: wraps every response, including the demo-mode refusals above,
    # with the headers the web UI's WASM build needs for multi-threaded skwasm.
    app.add_middleware(CrossOriginIsolationMiddleware)
    app.state.config = config
    app.state.box_power_off_timer = BoxPowerOffTimer(config.server)
    app.state.bind_host = bind_host
    app.state.overrides_file = overrides_file
    app.state.overrides = dict(overrides)
    app.state.plugin_inventory = PluginInventory()

    def plugin_catalog_enabled() -> bool:
        return app.state.config.server.plugin_catalog_enabled

    app.state.plugin_catalog = PublicCatalog.from_environment(
        enabled=plugin_catalog_enabled
    )

    def known_renderers() -> tuple:
        return tuple(app.state.renderer_registry.list())

    plugin_compatibility = CatalogCompatibility()
    app.state.plugin_operations = PluginOperations(
        app.state.plugin_catalog,
        plugin_compatibility,
        known_renderers,
        supported=lambda: not app.state.config.server.demo_mode
        and installation_supported(),
        # Built later in create_app; asked for only once a request comes.
        lifecycle=lambda: getattr(app.state, "plugin_lifecycle", None),
    )
    register_plugin_routes(
        app,
        app.state.plugin_inventory,
        app.state.plugin_catalog,
        enabled=plugin_catalog_enabled,
        compatibility=plugin_compatibility,
        renderers=known_renderers,
        operations=app.state.plugin_operations,
    )
    # Renderer services exist before the play queue: playback runs through a
    # renderer session, so the queue needs the registry and the session pool.
    async def _replace_renderer_session(old_session: RendererLink):
        await old_session.replace()

    renderer_prefs = RendererPreferences(
        os.path.join(paths.state_dir(), "renderers.json")
    )
    renderer_registry = RendererRegistry(
        replace_session=_replace_renderer_session, prefs=renderer_prefs
    )
    renderer_sessions = SessionPool(renderer_registry, get_server_id())
    renderer_registry.set_on_removed(renderer_sessions.handle_renderer_removed)
    profiles = DspProfiles(Path(paths.state_dir()))
    app.include_router(profiles.router())
    renderer_configs = RendererConfigService(renderer_registry)
    output_capabilities = OutputCapabilityTracker(renderer_registry)

    async def stop_for_upgrade(renderer_id: str) -> None:
        # The arbiter drains the queue's sender and hands plugins back normally.
        await player_context.playback_arbiter.vacate(renderer_id)
        # A speaker test is not an arbiter owner, but can also hold a session.
        session = renderer_sessions.get(renderer_id)
        if session is not None:
            await session.close()

    renderer_upgrades = RendererUpgradeService(
        renderer_registry,
        lambda renderer_id: renderer_sessions.get(renderer_id) is not None,
        stop_for_upgrade,
    )
    renderer_sessions.set_upgrade_guard(renderer_upgrades.is_upgrading)
    app.state.renderer_registry = renderer_registry
    app.state.renderer_sessions = renderer_sessions
    app.state.renderer_configs = renderer_configs
    app.state.renderer_upgrades = renderer_upgrades
    app.state.transcoder = TranscoderClient()
    app.state.transcoder.start()

    player_context = await setup(
        config,
        app.state.overrides,
        renderer_registry,
        renderer_prefs,
        renderer_sessions,
        output_capabilities,
        app.state.transcoder,
        app.state.overrides_file,
    )
    logger.info("Input modules found: %s", list(modules.prepared_input_modules.keys()))
    app.state.player_context = player_context
    app.state.module_health_task = asyncio.create_task(modules.watch_health())
    app.state.demo_renderer = (
        DemoRenderer(
            renderer_registry,
            renderer_sessions,
            renderer_configs,
            lambda token: player_context.playqueue.stream_duration_ms(
                to_stream_id(token)
            ),
        )
        if config.server.demo_mode
        else None
    )

    # Renderer topology rides the queue event bus, so clients stop polling
    # /renderer/list to notice a renderer coming or going.
    renderer_registry.set_on_changed(
        renderers=lambda rows: player_context.playqueue_eventbus.dispatch(
            RenderersChangedEvent(renderers=rows)
        ),
        current=lambda active, selected: player_context.playqueue_eventbus.dispatch(
            CurrentRendererChangedEvent(
                renderer_id=active, selected_renderer_id=selected
            )
        ),
    )
    levels = LevelRelay(renderer_registry, renderer_sessions)
    app.state.levels = levels
    app.state.playback_events = PlaybackEventRelay(
        renderer_registry,
        renderer_sessions,
        player_context.playqueue_eventbus.dispatch,
    )

    # Search-suggestion engine: validated against the user's own library
    # (localfiles) when it is enabled — a discovery catalog like Jamendo has
    # everything, so validating against it proves nothing. Attestation runs
    # in the background for the server's lifetime; serving never blocks.
    app.state.suggestions = SuggestionEngine(
        lambda: modules.enabled_input_module("localfiles"), config.search
    )
    app.state.suggestions_task = asyncio.create_task(
        app.state.suggestions.refresh_loop()
    )

    # Collections are the server's own source: browsable and searchable by
    # name, with no audio of its own. Writes have their own API.
    app.state.collections = CollectionStore(
        os.path.join(paths.state_dir(), "collections.db")
    )

    def _plugin_sources() -> List[RegisteredSource]:
        entries: List[RegisteredSource] = []
        for name in modules.enabled_input_modules:
            plugin = modules.prepared_input_modules[name]
            if not isinstance(plugin.interface, InputModule):
                continue
            # The title /server/modules shows — reads the Pydantic `title`
            # declared on the config's `name` field, so a source is named the
            # same wherever it appears.
            config = plugin.plugin_context.config
            entries.append(
                RegisteredSource(
                    name=name,
                    title=config.__class__.model_fields["name"].title or config.name,
                    source=plugin.interface,
                    preview=root_preview_of(plugin.interface),
                )
            )
        return entries

    def _source_title(name: str) -> str:
        entry = _browse_registry.get(name) if _browse_registry else None
        return entry.title if entry is not None else name

    def _adopters() -> List[Adopter]:
        """Enabled plugins whose library can keep folders from storage."""
        found = []
        for name in sorted(modules.enabled_input_modules):
            prepared = modules.prepared_input_modules[name]
            instance = prepared.plugin_instance
            if not isinstance(instance, LibraryAdopter):
                continue
            cfg = prepared.plugin_context.config
            title = cfg.__class__.model_fields["name"].title or cfg.name
            found.append(Adopter(module=name, title=title, library=instance))
        return found

    storage = StorageManager(
        config=lambda: config.storage,
        media_dir=paths.media_dir(),
        dispatch=player_context.playqueue_eventbus.dispatch,
        adopters=_adopters,
    )
    app.state.storage = storage

    def _network_browsing() -> bool:
        return config.storage.drives_enabled and not config.server.demo_mode and storage.can_mount()

    def _volume_of(path: str) -> str:
        location = storage.location_of(path)
        return location.volume_id if location is not None else ""

    drive_io = app.state.drive_io = DriveIO(lane_of=_volume_of)
    storage.subscribe(
        lambda volumes: drive_io.retain_volumes({v.id for v in volumes if v.state == VolumeState.MOUNTED})
    )
    drives = DrivesModule(
        storage,
        paths.cache_dir(),
        enabled=lambda: config.storage.drives_enabled,
        io=drive_io,
        network_browsing=_network_browsing,
    )
    app.state.drives = drives
    server_folders = ServerFolders(storage, drive_io)
    modules.core_input_modules = {drives.module_name(): drives}

    global _browse_registry
    collections_source = CollectionsSource(app.state.collections, _source_title)
    _browse_registry = BrowseSourceRegistry(
        _plugin_sources,
        [
            RegisteredSource(
                name=collections_source.module_name(),
                title=collections_source.display_name(),
                source=collections_source,
                builtin=True,
            ),
            drives.registered_source(),
        ],
    )

    # Composed catalog-card backgrounds, generated lazily off the browse path.
    # Both resolvers return None for absent sources (no raise): the first
    # browses the catalog being drawn, the second reads a child's cover off
    # disk, which only a plugin can do.
    def _art_browse_resolver(entity_id: EntityId) -> Optional[BrowseSource]:
        entry = _browse_registry.get(entity_id.source) if _browse_registry else None
        return entry.source if entry is not None else None

    def _art_resource_resolver(source: str) -> Optional[InputModule]:
        return modules.enabled_input_module(source)

    app.state.catalog_art = CatalogArtService(
        os.path.join(paths.cache_dir(), "catalog_art"),
        _art_browse_resolver,
        _art_resource_resolver,
    )
    app.state.catalog_art_task = asyncio.create_task(app.state.catalog_art.run())

    # Switches are read live, so a settings change applies without restart.
    async def _playback_stopped() -> bool:
        playback = await app.state.player_context.playqueue.get_playback_state()
        # None: nothing has played yet.
        return playback.state in (PlayerStateEnum.STOPPED, None)

    async def _renderers_ready() -> bool:
        """Renderers go first: a release can move the protocol they speak, and
        one left behind on another machine has to be reachable to be fixed."""
        checker = update_check.checker
        progress = await renderer_upgrades.bring_forward(
            checker.latest_renderer,
            installer_covers_local=checker.installed_renderer is not None,
        )
        return progress.done

    app.state.release_notes = ReleaseNotes(
        Path(paths.cache_dir()) / "release_notes.json"
    )
    app.state.update_check_task = asyncio.create_task(
        update_check.checker.run(
            enabled=lambda: app.state.config.server.update_check,
            auto_upgrade_enabled=lambda: app.state.config.server.auto_upgrade
            and not app.state.config.server.demo_mode,
            playback_stopped=_playback_stopped,
            renderers_ready=_renderers_ready,
            feed_read=app.state.release_notes.follow,
        )
    )
    app.state.wake_update_check = update_check.checker.wake

    modules.flush_overrides(app.state.overrides)

    def _rebuild_settings_schema() -> None:
        """What the settings page is built from, derived from the plugins
        loaded now: the dynamic-field and options registries, the schema
        version a write must echo, the read-only paths, and the optional
        packages the plugins offer. Rebuilt whenever a
        plugin comes, goes or is set up again — not per request, where the
        same work would be repeated for a quantity that moves rarely."""
        app.state.dynamic_field_registry = build_dynamic_field_registry(
            modules.prepared_input_modules, modules.prepared_devices,
        )
        app.state.options_registry = OptionsRegistry()
        app.state.page_banners = page_banners(config)
        ok_in = {
            name: m.plugin_context.config
            for name, m in modules.prepared_input_modules.items()
            if m.health_state != ModuleHealthState.ERROR
        }
        err_in = {
            name: (m.plugin_context.config, m.error_message or "Unknown error")
            for name, m in modules.prepared_input_modules.items()
            if m.health_state == ModuleHealthState.ERROR
        }
        ok_dev = {
            name: d.plugin_context.config
            for name, d in modules.prepared_devices.items()
            if d.health_state != ModuleHealthState.ERROR
        }
        err_dev = {
            name: (d.plugin_context.config, d.error_message or "Unknown error")
            for name, d in modules.prepared_devices.items()
            if d.health_state == ModuleHealthState.ERROR
        }
        schema = build_presentation(
            base_config=config,
            input_modules=ok_in,
            devices=ok_dev,
            input_modules_with_errors=err_in,
            devices_with_errors=err_dev,
            dynamic_field_registry=app.state.dynamic_field_registry,
            page_banners=app.state.page_banners,
        )
        app.state.schema_version = schema.schema_version
        app.state.readonly_paths = readonly_paths(schema)
        app.state.restart_paths = restart_paths(schema)
        register_plugin_options(
            app.state.options_registry,
            schema,
            modules.prepared_input_modules,
            modules.prepared_devices,
        )
        app.state.dynamic_paths = frozenset(app.state.dynamic_field_registry.keys())
        forget_assets()
        app.state.installability = Installability.of(
            build_optional_packages_registry(
                modules.prepared_input_modules, modules.prepared_devices
            ),
            InstallHistory.read(),
        )

    _rebuild_settings_schema()
    app.state.rebuild_settings_schema = _rebuild_settings_schema
    # Volume and power are answered by whichever module owns the *active*
    # renderer, so the target is resolved per request rather than bound here.
    device_router = player_context.device_router
    assert device_router is not None  # setup() always builds one
    app.state.device_router = device_router
    app.state.replaygain = ReplayGainController(
        renderer_registry,
        renderer_prefs,
        device_router,
        player_context.playqueue_eventbus,
        player_context.ext_device_eventbus,
    )
    app.state.plugin_lifecycle = PluginLifecycle(
        modules,
        overrides=app.state.overrides,
        playqueue=player_context.playqueue,
        arbiter=player_context.playback_arbiter,
        device_router=device_router,
        replaygain=app.state.replaygain,
        storage=storage,
        device_automation=lambda: internal_modules.device_automation,
        republish=lambda: modules.refresh_health(publish=True),
        rebuild_schema=_rebuild_settings_schema,
        packages_changed=lambda: _requeue(),
    )
    # Every session opens with the volume policy its renderer's wiring implies.
    renderer_sessions.set_volume_policy(device_router.session_volume_policy)
    # Under /server so the browser-player mount at "/" cannot shadow it, and
    # check_dir off so a packaging slip costs the speaker test, not the boot.
    app.mount(
        TONE_ROUTE,
        StaticFiles(directory=TONE_DIR, check_dir=False),
        name=TONE_MOUNT_NAME,
    )
    arbiter = player_context.playback_arbiter
    assert arbiter is not None  # setup() always builds one

    async def _prepare_tone(session: PlaybackSession) -> None:
        automation = internal_modules.device_automation
        if automation is not None:
            await automation.prepare_test_tone(session)

    test_tone = TonePlayer(
        renderer_registry, renderer_sessions, arbiter.vacate, prepare_output=_prepare_tone
    )
    app.state.test_tone = test_tone

    @app.get("/queue/list")
    async def read_queue_list(offset: int = 0, limit: int = 10):
        return await player_context.playqueue.list(offset=offset, limit=limit)

    queue_adding = app.state.queue_adding = asyncio.Lock()

    @app.post("/queue/add")
    async def add_entity_to_queue(ids: list[str], index: Optional[int] = None):
        playqueue = player_context.playqueue
        limit = DEMO_QUEUE if app.state.config.server.demo_mode else QUEUE
        await limit.refuse_past(playqueue, len(ids))
        items = await tracks_for(ids, browse_source_from_id, enabled_input_module)
        # Concurrent adds that each fit must not together pass the limit.
        async with queue_adding:
            await limit.refuse_past(playqueue, len(items))
            await playqueue.add(items, index)
        return {"message": "Items added to queue", "count": len(items)}

    @app.post("/queue/replace")
    async def replace_queue(ids: list[str]):
        """Replace the queue with the tracks behind ``ids``, taken as by
        /queue/add. Only the new tracks count against the queue limit, and ids
        that come to no tracks are refused with 422. A refused or failed
        replacement leaves the queue as it was, and no other request finds it
        empty on the way."""
        playqueue = player_context.playqueue
        limit = DEMO_QUEUE if app.state.config.server.demo_mode else QUEUE
        limit.refuse_replacement(len(ids))
        items = await tracks_for(ids, browse_source_from_id, enabled_input_module)
        if not items:
            raise HTTPException(status_code=422, detail=NO_TRACKS)
        limit.refuse_replacement(len(items))
        # Else an add that passed its check could land on the new tracks.
        async with queue_adding:
            await playqueue.replace(items)
        return {"message": "Queue replaced", "count": len(items)}

    def _keep_playing() -> KeepPlayingController:
        if internal_modules.keep_playing is None:
            raise HTTPException(status_code=503, detail="The queue is starting")
        return internal_modules.keep_playing

    def _announce_keep_playing() -> None:
        if internal_modules.keep_playing is not None:
            internal_modules.keep_playing.announce()

    app.state.announce_keep_playing = _announce_keep_playing

    @app.put("/queue/keep_playing")
    async def set_keep_playing(enabled: bool = Body(..., embed=True)):
        """Turn Keep playing on or off, as saving the setting would. Turned on
        while the queue stands at its last track, or has played it out, it
        carries the queue on at once and plays on if playback had ended; the
        answer's ``count`` says how many tracks came, 0 when no source had any."""
        controller = _keep_playing()
        saved = await app.state.apply_config_changes({KEEP_PLAYING: enabled})
        if isinstance(saved, Response):
            return saved
        added = await controller.resume() if enabled else 0
        return {"enabled": app.state.config.queue.keep_playing, "count": added}

    @app.post("/queue/similar")
    async def queue_similar(count: Optional[int] = Query(None, ge=1, le=50)):
        """Queue tracks like the playing one right after it, from the playing
        track's own source. ``count`` defaults to the queue setting's
        tracks per source; the answer says how many came, 0 when the source
        has none to offer."""
        added = await _keep_playing().more_like_current(count)
        return {"message": "Similar tracks added", "count": added}

    @app.post("/queue/dislike")
    async def queue_dislike():
        """Turn the playing track down until the queue is cleared or replaced,
        and skip it. Keep playing and /queue/similar steer away from it."""
        if not await _keep_playing().dislike_current():
            raise HTTPException(status_code=409, detail="Nothing is playing")
        return {"message": "Ok"}

    @app.put("/queue/play")
    async def queue_play(index: Union[int, None] = None):
        await player_context.playqueue.play(index)
        return {"message": "Ok"}

    @app.put("/queue/pause")
    async def queue_pause(paused: bool = True):
        await player_context.playqueue.pause(paused)
        return {"message": "Ok"}

    @app.put("/queue/next")
    async def queue_next():
        await player_context.playqueue.next()
        return {"message": "Ok"}

    @app.put("/queue/prev")
    async def queue_prev():
        await player_context.playqueue.prev()
        return {"message": "Ok"}

    @app.put("/queue/stop")
    async def queue_stop():
        await player_context.playqueue.stop()
        return {"message": "Ok"}

    @app.put("/queue/current_track/seek")
    async def queue_seek(position_ms: int):
        value = await player_context.playqueue.seek(position_ms)
        return {"message": "Ok", "position_ms": value}

    register_browse_routes(
        app,
        browse_source_from_id,
        parse_entity_id,
        lambda offset, limit: browse_registry().root_listing(offset, limit),
        app.state.catalog_art.decorate,
    )

    @app.get("/catalog/art/{file_name}")
    async def get_catalog_art(file_name: str):
        """Serve a generated catalog-card background. The name is fingerprinted,
        so the bytes at a URL never change — hence the immutable cache header."""
        path = app.state.catalog_art.art_file(file_name)
        if path is None:
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(
            path,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    register_search_routes(
        app,
        extract_browse_sources,
        extract_modules,
        lambda: app.state.config.search,
        app.state.catalog_art.decorate,
    )

    register_collection_routes(
        app, app.state.collections, browse_source_from_id, enabled_input_module
    )

    @app.get("/ai_search/suggestions")
    async def ai_search_suggestions(
        count: int = Query(
            default=8, ge=1, le=32,
            description="How many suggestions to return",
        ),
        tz_offset_min: Optional[int] = Query(
            default=None, ge=-720, le=840,
            description=(
                "Client's UTC offset in MINUTES, east positive (UTC+3 = 180, "
                "UTC-5 = -300; Dart: DateTime.now().timeZoneOffset.inMinutes) "
                "— so 'morning' means the listener's morning, not the "
                "server's. Omitted: the server's local clock decides."
            ),
        ),
    ) -> SuggestionList:
        """Ready-to-run ``/ai_search`` queries matched to the current moment
        (daypart + in-window holidays), validated against the local library,
        plus one experimental slot."""
        now = None
        if tz_offset_min is not None:
            now = datetime.now(timezone(timedelta(minutes=tz_offset_min)))
        return app.state.suggestions.suggest(count, now=now)

    @app.post("/indexer/rescan", status_code=202)
    async def indexer_rescan() -> dict:
        """Request the local library's normal filesystem check."""
        module = enabled_input_module("localfiles")
        request = getattr(module, "request_rescan", None)
        if request is None:
            raise HTTPException(
                501, "This localfiles plugin does not support manual scans"
            )
        try:
            await request()
        except RuntimeError:
            raise HTTPException(503, "The library indexer is unavailable") from None
        return {"status": "accepted"}

    @app.get("/indexer/status")
    async def indexer_status(sources: Optional[str] = None) -> dict:
        """Return pipeline progress (indexing / enrichment / embedding
        stages) for each configured input module."""
        input_modules: List[InputModule] = extract_modules(sources)
        result = {}
        for module in input_modules:
            if hasattr(module, "get_indexer_status"):
                try:
                    status = await module.get_indexer_status()
                    if module.module_name() == "localfiles" and "indexing" in status:
                        status["indexing"]["rescan_supported"] = hasattr(
                            module, "request_rescan"
                        )
                    result[module.module_name()] = status
                except Exception:
                    pass
        return result

    @app.get("/queue/events")
    async def stream(request: Request):
        async def process_events():
            async with player_context.playqueue_eventbus.stream(
                list(PlayQueueEventType)
            ) as stream:
                try:
                    async for event in stream:
                        if await request.is_disconnected():
                            break

                        if event is not None:
                            yield event.model_dump_json() + "\n"

                except asyncio.CancelledError:
                    logger.debug("Event stream cancelled")
                    return
                except Exception as e:
                    logger.error(f"Error processing events: {e}")
                    yield json.dumps({"error": str(e)}) + "\n"

        return StreamingResponse(process_events(), media_type="text/event-stream")

    @app.get("/device/events")
    async def device_stream(request: Request):
        async def process_device_events():
            async with player_context.ext_device_eventbus.stream(
                list(ExtDeviceEventType)
            ) as stream:
                try:
                    async for event in stream:
                        if await request.is_disconnected():
                            break

                        if event is not None:
                            yield event.model_dump_json() + "\n"

                except asyncio.CancelledError:
                    logger.debug("Device event stream cancelled")
                    return
                except Exception as e:
                    logger.error(f"Error processing device events: {e}")
                    yield json.dumps({"error": str(e)}) + "\n"

        return StreamingResponse(
            process_device_events(), media_type="text/event-stream"
        )

    @app.get("/queue/state")
    async def state() -> PlaybackState:
        return await player_context.playqueue.get_playback_state()

    @app.get("/queue/control")
    async def control() -> PlaybackControl:
        return player_context.playback_arbiter.control

    @app.get("/queue/mode")
    async def mode():
        return await player_context.playqueue.get_playback_mode()

    @app.put("/queue/mode")
    async def set_mode(
        shuffle: Optional[bool] = None,
        repeat_single: Optional[bool] = None,
        repeat_all: Optional[bool] = None,
    ):
        await player_context.playqueue.set_playback_mode(
            shuffle, repeat_single, repeat_all
        )
        return {"message": "Ok"}

    @app.put("/queue/clear")
    async def clear():
        await player_context.playqueue.clear()
        return {"message": "Ok"}

    @app.post("/queue/remove")
    async def remove(index: int):
        await player_context.playqueue.remove([index])
        return {"message": "Ok"}

    @app.put("/queue/move")
    async def queue_move(from_index: int, to_index: int):
        await player_context.playqueue.move(from_index, to_index)
        return {"message": "Ok"}

    @app.get("/device/list")
    async def device_supported_functions():
        device = device_router.current()
        if device is None:
            return {"message": "No device configured"}

        return device.supported_functions()

    @app.get("/device/get_volume")
    async def get_volume() -> DeviceVolume:
        device = device_router.current()
        if device is None:
            return DeviceVolume(supported=False)

        return await device.get_volume()

    @app.put("/device/set_volume")
    async def set_volume(volume: int):
        device = device_router.current()
        if device is None:
            return {"message": "No device configured"}

        await device.set_volume(volume)
        return {"message": "Ok"}

    register_favorite_routes(
        app,
        extract_modules,
        input_module_from_id,
        parse_entity_id,
        player_context.playqueue_eventbus.dispatch,
    )

    @app.post("/playlist/create")
    async def playlist_create(name: str, description: str, source: str = "localfiles"):
        return (
            await enabled_input_module(source).playlist_create(name, description)
        ).model_dump(exclude_unset=True)

    @app.put("/playlist/update")
    async def playlist_update(
        playlist_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ):
        return (
            await input_module_from_id(playlist_id).playlist_update(
                playlist_id, name, description
            )
        ).model_dump(exclude_unset=True)

    @app.delete("/playlist/delete")
    async def playlist_delete(playlist_id: str):
        await input_module_from_id(playlist_id).playlist_delete(playlist_id)
        return {"message": "Ok"}

    @app.post("/playlist/add_tracks")
    async def playlist_add_tracks(
        playlist_id: str, track_ids: List[str], allow_duplicates: bool = True
    ):
        return (
            await input_module_from_id(playlist_id).playlist_add_tracks(
                playlist_id, track_ids, allow_duplicates
            )
        ).model_dump(exclude_unset=True)

    @app.get("/playlist/list")
    async def playlist_user_list(
        sources: Optional[str] = None, offset: int = 0, limit: int = 25
    ):
        listings: list[BrowseSource] = extract_browse_sources(sources)

        return await k_way_merge_browse_items(
            [source.playlist_user_list for source in listings],
            compared_value=lambda item: item.timestamp,
            offset=offset,
            limit=limit,
        )

    @app.delete("/playlist/remove_tracks")
    async def playlist_remove_tracks(playlist_id: str, playlist_track_ids: List[str]):
        return (
            await input_module_from_id(playlist_id).playlist_remove_tracks(
                playlist_id, playlist_track_ids
            )
        ).model_dump(exclude_unset=True)

    register_config_routes(
        app, config, modules, settings_changed=app.state.plugin_lifecycle.settings_changed
    )
    app.state.receivers = ReceiverRegistry(
        modules, player_context.playqueue_eventbus.dispatch
    )
    player_context.receiver_changed = app.state.receivers.changed
    register_receiver_routes(app, app.state.receivers)
    app.state.receivers.changed()

    async def _storage_location_of(entity_id: EntityId):
        module = modules.enabled_input_module(entity_id.source)
        # The class beneath the per-call timeout wrapper says what it is.
        if not isinstance(getattr(module, "wrapped", module), StorageBacked):
            return None
        return await module.storage_location(entity_id)

    app.state.nfs_discovery = NfsDiscovery(
        hosts=lambda: [r.host for r in config.storage.mounts if isinstance(r, NfsMount) and r.host]
    )
    devices = StorageDevices(
        storage,
        lambda: config.storage,
        app.state.nfs_discovery,
        saving_through(app.state.apply_config_changes),
    )
    register_device_routes(app, devices)
    register_network_routes(app, storage, devices, app.state.nfs_discovery, _network_browsing, drives.volume_item)
    register_storage_routes(
        app,
        storage,
        location_of=_storage_location_of,
        current_value=app.state.config_value,
        apply_changes=app.state.apply_config_changes,
        list_folders=server_folders.list,
        devices=devices,
    )
    register_power_off_timer_route(
        app, app.state.box_power_off_timer, player_context.playqueue
    )

    @app.get("/server/version")
    def get_version_info():
        """Get version information for the server."""
        return {
            "server_version": get_version(),
            "api_version": get_rest_api_version(),
            "name": "kalinka-player",
            "plugin_management": {
                **PLUGIN_MANAGEMENT_CAPABILITIES,
                **app.state.plugin_operations.capabilities(),
                "enabled": app.state.config.server.plugin_catalog_enabled,
            },
            "storage": {
                "volumes": True, "mounts": True, "adopt": True, "folders": True, "devices": True,
                "smb": _network_browsing(),
            },
            "queue": {
                "keep_playing": app.state.config.queue.keep_playing,
                "similar": True,
                "dislike": True,
            },
            "meter": {"levels": True, "spectrum": True},
        }

    register_upgrade_routes(
        app,
        renderer_upgrades,
        app.state.release_notes,
        demo_mode=lambda: app.state.config.server.demo_mode,
        update_check_enabled=lambda: app.state.config.server.update_check,
    )

    queueing = asyncio.Lock()

    async def _queue_required_packages(
        requested: Sequence[str] = (), hold_failed: bool = False
    ):
        # One at a time, so an answer read before a later save never lands last.
        async with queueing:
            return await queue_required_packages(
                modules.prepared_input_modules,
                modules.prepared_devices,
                app.state.installability,
                requested,
                hold_failed,
            )

    app.state.queue_required_packages = _queue_required_packages

    async def _requeue(hold_failed: bool = False) -> None:
        """Queue without failing the caller: the start, and a plugin set up
        or taken down meanwhile, change what the next start installs."""
        try:
            await _queue_required_packages(hold_failed=hold_failed)
        except Exception:  # noqa: BLE001 — the queue is for the next start; nothing else waits on it
            logger.exception("Could not queue the optional packages needed")

    # A feature turned on whose install never ran, or that an upgrade
    # gave a new package, installs at the next start however it comes.
    app.state.package_queue_task = asyncio.create_task(_requeue(hold_failed=True))

    @app.put("/server/restart")
    async def restart_server(payload: Optional[Dict[str, Any]] = None):
        """Request a full systemd-driven restart of the server.

        Before triggering the restart, the server queues what an optional
        ``{"install": [...]}`` body asks for, then what the plugins'
        ``required_packages()`` name, as a settings save does, so the
        bootstrap-time install runs on the way back up.

        The explicit body is kept as a power-user override, and to retry
        an install that failed. Unknown keys in the body, and keys with no
        wheel declared for this box, are rejected with 400, and then nothing
        is queued or restarted.
        """
        body_requested: list[str] = []
        if payload and isinstance(payload, dict):
            raw = payload.get("install") or []
            if raw and not isinstance(raw, list):
                raise HTTPException(
                    status_code=400, detail="'install' must be a list of keys"
                )
            body_requested = [str(k) for k in raw]

        try:
            accepted, rejected = await _queue_required_packages(body_requested)
        except OSError as e:
            logger.error("Failed to write pending installs: %s", e)
            raise HTTPException(
                status_code=500,
                detail="Failed to record install request",
            ) from e
        if rejected:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Unknown optional-package keys",
                    "rejected": rejected,
                    "accepted": accepted,
                },
            )

        try:
            update_check.request_restart()
        except OSError as e:
            logger.error("Failed to write restart trigger: %s", e)
            raise HTTPException(
                status_code=500, detail="Failed to request restart"
            ) from e
        return {"message": "restarting", "install_queued": accepted}

    @app.post("/server/test_tone")
    async def server_test_tone(
        request: Request, payload: Optional[Dict[str, Any]] = None
    ):
        """Play a test tone on one channel of a renderer.

        Body: `{"channel": "left"|"right"|"both", "renderer_id": "<id>"}`.
        Without `renderer_id` — the setup wizard sends a legacy `device`
        instead, naming an ALSA setting that no longer exists — the tone goes
        to the active renderer.

        Playback on that renderer stops first: the tone needs the renderer to
        itself, and a queue left running would be reported as playing while
        something else is audible.

        The tone URL is formed from the address the renderer dialed to register:
        the caller's own route to this server proves nothing about the
        renderer's. The request is the fallback when that address is unknown.

        Never answers 404 or 405. Older clients read either as "this server
        cannot play tones at all" and tell the user to upgrade, which would be
        the wrong advice for an unknown renderer.
        """
        payload = payload or {}
        channel = tone_channel(str(payload.get("channel", "both")))
        renderer_id = payload.get("renderer_id") or renderer_registry.active_id()
        if not renderer_id:
            raise HTTPException(
                status_code=503, detail="No renderer is connected"
            )
        record = renderer_registry.get(renderer_id)
        if record is None:
            raise HTTPException(
                status_code=409, detail="Unknown or disconnected renderer"
            )
        source_url = (
            tone_url(record.server_addr, channel)
            if record.server_addr is not None
            else str(request.url_for(TONE_MOUNT_NAME, path=tone_filename(channel)))
        )
        try:
            await test_tone.play(renderer_id, channel, source_url)
        except RendererBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except (RendererUnavailable, SessionNotActive) as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except (SessionOpenFailed, asyncio.TimeoutError) as exc:
            raise HTTPException(
                status_code=504, detail=str(exc) or "the renderer did not answer"
            )
        return {"message": "Ok", "channel": channel}

    @app.get("/server/optional_packages")
    def get_optional_packages():
        """Return the catalog of plugin-declared optional packages.

        Each entry includes pip_spec, description, import_name, whether
        the package resolves in the current process, and whether the key
        is in the pending-installs queue. Which packages a *running*
        plugin currently needs is surfaced via
        ``GET /server/modules`` → ``missing_packages`` on each module.
        """
        return build_optional_packages_catalog(
            modules.prepared_input_modules,
            modules.prepared_devices,
        )

    def _module_entry(prepared) -> ModuleDescriptor:
        """One prepared plugin as clients see it, in the state it last
        reported, offering only the packages this box can install."""
        cfg = prepared.plugin_context.config
        state = app.state.installability.as_offered(prepared.state)
        return ModuleDescriptor(
            name=cfg.name,
            title=cfg.__class__.model_fields["name"].title or cfg.name,
            icon=module_icon(type(cfg)),
            icons=module_icons(cfg),
            enabled=cfg.enabled,
            state=state.state,
            error_message=state.message,
            missing_packages=state.missing_packages,
            capabilities=list(dict.fromkeys([
                *capabilities_of(prepared.interface),
                *(["receiver_control"]
                  if getattr(prepared.plugin_class, "RECEIVER", None) else []),
            ])),
        )

    def _builtin_entries() -> List[ModuleDescriptor]:
        """Sources the server provides itself.

        They carry no config, no packages and no failure of their own, and are
        listed so a client can browse and search them — and skip the planes
        they do not have.
        """
        return [
            ModuleDescriptor(
                name=entry.name,
                title=entry.title,
                icon=entry.icon,
                state=ModuleHealthState.READY,
                builtin=True,
                capabilities=capabilities_of(entry.source),
                count=entry.count() if entry.count is not None else None,
            )
            for entry in browse_registry().entries()
            if entry.builtin
        ]

    def _publish_modules() -> None:
        snapshot = ModulesSnapshot(
            input_modules=[
                *(_module_entry(m) for m in modules.prepared_input_modules.values()),
                *_builtin_entries(),
            ],
            devices=[_module_entry(d) for d in modules.prepared_devices.values()],
        )
        app.state.module_snapshot = snapshot
        app.state.receivers.changed()
        player_context.playqueue_eventbus.dispatch(
            ModulesChangedEvent(
                input_modules=snapshot.input_modules, devices=snapshot.devices
            )
        )

    # On the queue bus, so clients follow a plugin without asking again.
    modules.set_on_changed(_publish_modules)
    app.state.republish_modules = partial(modules.refresh_health, publish=True)
    # A drive coming or going is what turns Drives' catalogs on or off.
    storage.after_change(app.state.republish_modules)

    @app.get("/server/modules")
    async def list_modules():
        # What the last health check published: reading it asks no plugin.
        return app.state.module_snapshot

    register_module_icon_routes(
        app,
        lambda: (
            prepared.plugin_context.config
            for prepared in (
                *modules.prepared_input_modules.values(),
                *modules.prepared_devices.values(),
            )
        ),
    )

    @app.get("/resource/{file_name:path}")
    async def get_resource(file_name: str):
        file_path = None
        for owner in modules.serving_input_modules():
            file_path = await owner.get_resource_path(file_name)
            if file_path:
                resolved_path = Path(file_path).resolve()
                if resolved_path.is_file():
                    mime_type, _ = mimetypes.guess_type(str(file_path))
                    return FileResponse(resolved_path, media_type=mime_type)

        if not file_path:
            raise HTTPException(status_code=404, detail="File not found")

        resolved_path = Path(file_path).resolve()
        if not resolved_path or not resolved_path.is_file():
            raise HTTPException(status_code=404, detail="File not found")

        mime_type, _ = mimetypes.guess_type(str(file_path))

        return FileResponse(resolved_path, media_type=mime_type)

    register_content_route(app, set_up_input_module)
    register_live_audio_route(app, player_context.live_audio)
    register_repackaged_route(app, player_context.repackaged)

    def _configured_secrets() -> List[str]:
        configs = [app.state.config] + [
            plugin.plugin_context.config
            for plugin in (
                *modules.prepared_input_modules.values(),
                *modules.prepared_devices.values(),
            )
        ]
        return [secret for config in configs for secret in secret_values(config)]

    # Production reads the journal; the developer launcher tees into a file.
    app.state.log_export = ExportManager(
        os.path.join(paths.cache_dir(), "log-export"),
        JournalCatalog()
        if stream_is_journal(sys.stderr)
        else FileCatalog(os.path.join(paths.log_dir(), "server.log")),
        _configured_secrets,
    )
    register_log_export_routes(app, app.state.log_export)

    @app.websocket("/queue/ws")
    async def queue_websocket_endpoint(websocket: WebSocket):
        """WebSocket endpoint for real-time playback control and event streaming."""
        await handle_queue_websocket_connection(
            websocket, player_context.playqueue_eventbus, player_context.playqueue
        )

    @app.websocket("/device/ws")
    async def device_websocket_endpoint(websocket: WebSocket):
        """WebSocket endpoint for device control and event streaming."""
        await handle_device_websocket_connection(
            websocket, player_context.ext_device_eventbus, device_router.current
        )

    @app.websocket("/meter/ws")
    async def meter_websocket_endpoint(websocket: WebSocket):
        """The level of what plays, while the client stays (see level_meter)."""
        await levels.serve(websocket)

    @app.websocket("/renderer/ws")
    async def renderer_websocket_endpoint(websocket: WebSocket):
        """WebSocket endpoint for native renderers (binary protobuf)."""
        await handle_renderer_connection(
            websocket,
            config,
            renderer_registry,
            renderer_sessions,
            renderer_configs,
            renderer_upgrades,
            on_ready=_renderer_ready,
        )

    def _volume_control_modules() -> List[str]:
        return volume_control_modules(modules.prepared_devices)

    def _device_module_label(name: str) -> str:
        prepared = modules.prepared_devices.get(name)
        config = getattr(getattr(prepared, "plugin_context", None), "config", None)
        if config is None:
            return name
        field = config.__class__.model_fields.get("name")
        return (field.title if field is not None else None) or config.name or name

    # The Core's own settings for a renderer, answered with the renderer's.
    async def _output_settings_changed():
        await app.state.replaygain.refresh()
        await device_router.resync()

    async def _release_delegate(renderer_id: str, name: str) -> None:
        automation = internal_modules.device_automation
        if automation is not None and renderer_registry.serving_id() == renderer_id:
            await automation.release_delegate(name)

    def _leaves_dsd(renderer_id: str) -> bool:
        record = renderer_registry.get(renderer_id)
        return record is not None and record.leaves_dsd

    core_renderer_settings = CoreRendererSettings(
        renderer_prefs,
        lambda: [
            (name, _device_module_label(name)) for name in _volume_control_modules()
        ],
        _output_settings_changed,
        renderer_configs.get,
        app.state.player_context.playqueue.reopen_output,
        release_delegate=_release_delegate,
        sections=[
            TranscoderSection(
                renderer_prefs,
                lambda: app.state.transcoder.available,
                app.state.player_context.transcoded.settings_changed,
                _leaves_dsd,
            )
        ],
    )

    @app.get("/renderer/list")
    async def renderer_list():
        """Known renderers, their connection status, whether each runs on this
        machine (``local``), and which module controls each one's volume, with
        the modules available to be picked."""
        renderers = renderer_registry.list()
        behind = {
            candidate.renderer_id
            for candidate in renderer_upgrades.candidates(
                update_check.checker.latest_renderer
            )
        }
        for row in renderers:
            row["volume_control"] = renderer_prefs.volume_control(row["renderer_id"])
            row["update_available"] = row["renderer_id"] in behind
        return {
            "renderers": renderers,
            "volume_control_modules": _volume_control_modules(),
        }

    @app.get("/renderer/sessions")
    async def renderer_session_list():
        """Playback sessions this Core holds."""
        return {"server_id": get_server_id(), "sessions": renderer_sessions.list()}

    def _renderer_selection() -> Dict[str, Any]:
        return {
            "renderer_id": renderer_registry.serving_id(),
            "selected_renderer_id": renderer_registry.selected_id,
        }

    @app.get("/renderer/active")
    async def renderer_active():
        """The renderer playback runs on: `renderer_id` is the effective one,
        `selected_renderer_id` the client's pin (null = automatic)."""
        return _renderer_selection()

    @app.put("/renderer/active")
    async def renderer_select(payload: Dict[str, Any]):
        """Pin playback to a renderer.

        Body: `{"renderer_id": "<id>"}`, or null to return to automatic
        (first connected). Playback moves with it and resumes from its current
        position. A target that is busy or unreachable fails the request and
        leaves playback and the selection where they were.
        """
        renderer_id = payload.get("renderer_id")
        if renderer_id is not None and renderer_registry.get(renderer_id) is None:
            raise HTTPException(status_code=404, detail="Unknown renderer")
        try:
            await app.state.player_context.playqueue.switch_renderer(renderer_id)
        except RendererBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except RendererUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except (SessionOpenFailed, asyncio.TimeoutError) as exc:
            raise HTTPException(
                status_code=504, detail=str(exc) or "the renderer did not answer"
            )
        await device_router.resync()
        return _renderer_selection()

    @app.put("/renderer/{renderer_id}/volume-control")
    async def renderer_volume_control(renderer_id: str, payload: Dict[str, Any]):
        """Delegate this renderer's volume to another device module.

        Body: `{"module": "<plugin id>"}`, or null to hand control back to the
        renderer itself — the default for every renderer. Delegation belongs to
        a renderer whose output is wired into that device (an amp downstream),
        which is why it is per renderer and not a module-wide setting.
        """
        if renderer_registry.get(renderer_id) is None:
            raise HTTPException(status_code=404, detail="Unknown renderer")
        module = payload.get("module")
        outcome = (
            await core_renderer_settings.apply(
                renderer_id, {DEVICE_MODULE_PATH: module or RENDERER_ITSELF}
            )
        )[0]
        if not outcome["applied"]:
            raise HTTPException(status_code=400, detail=outcome["error"])
        return {"renderer_id": renderer_id, "volume_control": module}

    # Renderer settings are the renderer's own, so they are not part of
    # /server/config: they need no session, several Cores may edit them, and a
    # renderer coming or going must not churn the server's schema_version.
    @app.get("/renderer/{renderer_id}/config")
    async def renderer_config_get(renderer_id: str):
        """Settings schema and values, fetched from the renderer on demand.

        What the Core keeps about the renderer — which device module its output
        is wired into — is answered alongside, so one page shows both.
        """
        return await _renderer_config_call(_renderer_settings(renderer_id))

    async def _renderer_settings(renderer_id: str) -> dict:
        snapshot = await renderer_configs.get(renderer_id)
        await asyncio.to_thread(profiles.offer, snapshot)
        return core_renderer_settings.merge_into(snapshot, renderer_id)

    @app.put("/renderer/{renderer_id}/eq")
    async def renderer_eq_edit(renderer_id: str, payload: RewImport):
        """Apply the current EQ curve without publishing a named preset."""
        if renderer_registry.get(renderer_id) is None:
            raise HTTPException(404, "Unknown renderer")
        try:
            result = await _renderer_config_call(
                profiles.edit(renderer_id, payload, renderer_configs)
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        local_renderer.changed(renderer_id)
        return result

    @app.put("/renderer/{renderer_id}/config")
    async def renderer_config_put(renderer_id: str, payload: Dict[str, Any]):
        """Apply settings; the reply says what ended up in effect.

        Body: `{"changes": {"<path>": "<value>", ...}}`, with the paths as they
        came from the GET. Unlike /server/config there is no schema_version
        precondition: writes name individual paths, so a settings page that went
        stale cannot overwrite a field it did not touch.

        Core-owned paths are applied here and never reach the renderer, so the
        device mapping can be set while the renderer is offline.
        """
        changes = payload.get("changes", payload)
        if not isinstance(changes, dict) or not changes:
            raise HTTPException(status_code=400, detail="No changes given")
        if renderer_registry.get(renderer_id) is None:
            raise HTTPException(status_code=404, detail="Unknown renderer")
        result = await _renderer_config_call(
            _apply_renderer_settings(renderer_id, changes)
        )
        local_renderer.changed(renderer_id)
        return result

    async def _apply_renderer_settings(
        renderer_id: str, changes: Mapping[str, Any]
    ) -> dict:
        ours, theirs = core_renderer_settings.split(changes)
        playqueue = app.state.player_context.playqueue
        resume_at: Optional[ResumePoint] = None

        async def silence() -> None:
            nonlocal resume_at
            resume_at = await playqueue.halt_for_setting(renderer_id)
            await stop_renderer(renderer_id)

        if theirs:
            volume_change = (
                app.state.replaygain.changing_volume_mode(
                    renderer_id,
                    theirs["output.volume_mode"],
                    silence,
                )
                if "output.volume_mode" in theirs
                else nullcontext()
            )
            async with volume_change:
                result = await renderer_configs.update(renderer_id, theirs)
            # As the renderer does: full level waits for someone to press play.
            if resume_at is not None and theirs["output.volume_mode"] != "fixed":
                await playqueue.resume_from(resume_at)
        else:
            result = {
                "config_version": "",
                "effect": "instant",
                "outcomes": [],
            }
        outcomes = await core_renderer_settings.apply(renderer_id, ours)
        result["outcomes"] = outcomes + result["outcomes"]
        await app.state.replaygain.refresh()
        return result

    local_renderer = LocalRendererSettings(
        renderer_registry,
        renderer_prefs,
        _renderer_settings,
        _apply_renderer_settings,
    )
    app.state.local_renderer = local_renderer

    def _dsd_settings_carried_over(renderer_id: str) -> None:
        app.state.player_context.transcoded.settings_changed(renderer_id)
        local_renderer.changed(renderer_id)

    dsd_settings = DsdSettingsCarryOver(
        renderer_registry,
        renderer_prefs,
        renderer_configs.get,
        _dsd_settings_carried_over,
    )

    def _renderer_ready(renderer_id: str) -> None:
        # A restore may first give it the settings to carry over.
        dsd_settings.ready(renderer_id, after=local_renderer.ready(renderer_id))

    async def stop_renderer(renderer_id: str) -> None:
        session = renderer_sessions.get(renderer_id)
        if session is not None:
            with suppress(SessionNotActive):
                await session.stop()

    async def _renderer_config_call(awaitable):
        try:
            return await awaitable
        except RendererUnavailable as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="renderer did not answer")

    # Browser player (optional kalinka-web package). Mounted last so every API
    # route above wins; check_dir=False resolves per request, so installing the
    # bundle after startup works without a server restart.
    app.mount(
        "/",
        WebUiStaticFiles(directory=paths.web_ui_dir(), html=True, check_dir=False),
        name="web-ui",
    )

    return app
