"""``/server/config``: the settings page's layout, its values, and writes to
them.

A write is judged whole before any of it is kept (:mod:`config_validation`),
and the dry run answers what the save would.
"""

import asyncio
import logging
import subprocess
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Any, Awaitable, Callable, Dict

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse
from kalinka_plugin_sdk import ConfigIssue, paths

from . import supervisor_management
from .box_power_off import TIMER_PATHS
from .config_model import KalinkaConfig
from .config_overrides import save_overrides, store_override
from .config_schema_processor import (
    build_enum_options,
    build_presentation,
    build_static_values,
    build_values,
    get_field_value,
)
from .config_validation import (
    ConfigTargets,
    ConfigWriteError,
    blocking,
    changes_from_payload,
    commit_change,
    reconcile_written,
    stored_value,
    validate_changes,
)
from .keep_playing import SETTING as KEEP_PLAYING
from .module_timeout import PLUGIN_CALL_TIMEOUT_S
from .player_setup import ModuleHealthState, PreparedModuleCollection
from .server_identity import get_server_id
from .tasks import detach
from .update_check import SETTING as UPDATE_CHECK

logger = logging.getLogger(__name__.split(".")[-1])


SettingsChanged = Callable[[str, frozenset[str]], Awaitable[None]]
# How long a save waits for the plugins to take their settings in before it
# answers: a quick one is done by the time the client reads again, a slow one
# carries on after the answer and reports through the module listing.
APPLY_WAIT_S = 5.0


def register_config_routes(
    app: FastAPI,
    config: KalinkaConfig,
    modules: PreparedModuleCollection,
    settings_changed: SettingsChanged,
) -> None:
    """Mount the configuration routes on ``app``.

    @param modules Read on every request, as its plugins can be set up again
        while the server runs.
    @param settings_changed Told, once a save is persisted, which plugin's
        settings changed and which paths within them; it applies them,
        setting the plugin up again if it must. The save waits
        ``APPLY_WAIT_S`` for it and answers regardless: the answer says what
        was saved, the module's own state says what it made of it. Not told
        of a plugin one of whose saved fields is in ``restart_paths``: that
        save is for the restart the client runs next, which also installs
        the packages the plugin then needs.
    @note Reads ``schema_version``, ``dynamic_paths``, ``readonly_paths``,
        ``restart_paths``, ``page_banners``, ``dynamic_field_registry``,
        ``options_registry``, ``overrides`` and ``overrides_file`` off
        ``app.state`` per request.
    """

    # An image or a manual installation is already opted in. Only an explicit
    # saved preference overrides the package state; a new default must never
    # uninstall Supervisor from existing boxes.
    if "manage_box" not in config.server.model_fields_set:
        try:
            config.server.manage_box = (
                supervisor_management.installed_version() is not None
            )
        except (OSError, RuntimeError, subprocess.SubprocessError):
            logger.warning("Could not determine the installed Supervisor state")

    def _partition_modules_and_devices():
        successful_input_modules = {
            name: m.plugin_context.config
            for name, m in modules.prepared_input_modules.items()
            if m.health_state != ModuleHealthState.ERROR
        }
        failed_input_modules = {
            name: (m.plugin_context.config, m.error_message or "Unknown error")
            for name, m in modules.prepared_input_modules.items()
            if m.health_state == ModuleHealthState.ERROR
        }
        successful_devices = {
            name: d.plugin_context.config
            for name, d in modules.prepared_devices.items()
            if d.health_state != ModuleHealthState.ERROR
        }
        failed_devices = {
            name: (d.plugin_context.config, d.error_message or "Unknown error")
            for name, d in modules.prepared_devices.items()
            if d.health_state == ModuleHealthState.ERROR
        }
        return (
            successful_input_modules,
            failed_input_modules,
            successful_devices,
            failed_devices,
        )

    @app.get("/server/config/schema")
    def get_config_schema():
        ok_in, err_in, ok_dev, err_dev = _partition_modules_and_devices()
        schema = build_presentation(
            base_config=config,
            input_modules=ok_in,
            devices=ok_dev,
            input_modules_with_errors=err_in,
            devices_with_errors=err_dev,
            dynamic_field_registry=app.state.dynamic_field_registry,
            page_banners=app.state.page_banners,
        )
        return schema.model_dump(mode="json")

    @app.get("/server/config")
    async def get_config():
        started = monotonic()
        # Keep polling if approval arrives while a slower status view is resolving.
        enum_options = await build_enum_options(app.state.options_registry)
        options_ready = monotonic()
        ok_in, _err_in, ok_dev, _err_dev = _partition_modules_and_devices()
        known = await build_values(
            base_config=config,
            input_modules=ok_in,
            devices=ok_dev,
            dynamic_entries=app.state.dynamic_field_registry.values(),
        )
        values_ready = monotonic()
        known.values[supervisor_management.STATUS_PATH] = await asyncio.to_thread(
            supervisor_management.status_text,
            config.server.manage_box,
            Path(paths.state_dir()),
        )
        finished = monotonic()
        log = logger.info if finished - started >= 0.25 else logger.debug
        log(
            "GET /server/config took %.1f ms (options %.1f ms, values %.1f ms, "
            "supervisor %.1f ms)",
            (finished - started) * 1000,
            (options_ready - started) * 1000,
            (values_ready - options_ready) * 1000,
            (finished - values_ready) * 1000,
        )
        return {
            "schema_version": app.state.schema_version,
            "values": known.values,
            "secrets_set": sorted(known.secrets_set),
            "enum_options": {
                path: [opt.model_dump(mode="json") for opt in opts]
                for path, opts in enum_options.items()
            },
        }

    @app.get("/server/name")
    def get_server_name(response: Response):
        """The streamer's name and identity, for the local Supervisor's setup
        page, which asks on every poll and so cannot read ``/server/config``,
        and for a setup page served elsewhere that looks for this streamer
        by name once it has changed networks or names."""
        response.headers["Cache-Control"] = "no-store"
        # The same two values the streamer announces to its whole network over mDNS.
        response.headers["Access-Control-Allow-Origin"] = "*"
        return {"server_id": get_server_id(), "name": config.server.service_name}

    def _config_targets() -> ConfigTargets:
        return ConfigTargets(
            base_config=config,
            input_modules=modules.prepared_input_modules,
            devices=modules.prepared_devices,
        )

    async def _judge(
        payload: Dict[str, Any],
    ) -> tuple[Dict[str, Any], list[ConfigIssue]]:
        """The changes in a config write body and everything wrong with them.

        The dry run and the save ask exactly this, so neither can accept
        what the other would refuse.
        """
        try:
            changes = changes_from_payload(
                payload,
                app.state.schema_version,
                app.state.dynamic_paths,
                app.state.readonly_paths,
            )
            issues = await validate_changes(changes, _config_targets())
            if supervisor_management.MANAGE_PATH in changes:
                reason = await asyncio.to_thread(
                    supervisor_management.unavailable_reason
                )
                if reason:
                    issues.append(
                        ConfigIssue(
                            path=supervisor_management.MANAGE_PATH,
                            severity="error",
                            message=reason,
                        )
                    )
            return changes, issues
        except ConfigWriteError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    async def _tell_owners(applied: Dict[str, Any]) -> None:
        """Hand each plugin the paths of its own settings that changed, and
        the storage manager its own, so a change applies without a restart.
        A plugin with a field read once at startup among them is left alone:
        the restart applies that save whole."""
        restarting = getattr(app.state, "restart_paths", frozenset())
        by_plugin: Dict[str, set] = {}
        held: set[str] = set()
        for key in applied:
            root, _, rest = key.partition(".")
            if root not in ("input_modules", "devices"):
                continue
            name, _, path = rest.partition(".")
            if path:
                by_plugin.setdefault(name, set()).add(path)
            if key in restarting:
                held.add(name)
        for name in held:
            if by_plugin.pop(name, None) is not None:
                logger.info("%s settings are left for the restart", name)
        if by_plugin:
            applying = [
                detach(_apply_settings(name, frozenset(paths)))
                for name, paths in by_plugin.items()
            ]
            await asyncio.wait(applying, timeout=APPLY_WAIT_S)
        if "base_config.server.service_name" in applied:
            await _tell_the_name()
        storage = getattr(app.state, "storage", None)
        if storage is not None:
            if any(key.startswith("base_config.storage.") for key in applied):
                await storage.config_changed()
            elif any(key.startswith("input_modules.") for key in applied):
                await storage.refresh()

    async def _tell_the_name() -> None:
        """The streamer was renamed: the advertisement and every receiver
        that inherits the name follow."""
        discovery = getattr(app.state, "service_discovery", None)
        if discovery is not None:
            try:
                await asyncio.wait_for(discovery.config_changed(), PLUGIN_CALL_TIMEOUT_S)
            except Exception:  # noqa: BLE001 — the save stands; the next start advertises it
                logger.exception("Service discovery could not apply the server name")
        for name, prepared in modules.prepared_input_modules.items():
            if not prepared.set_up or getattr(prepared.plugin_class, "RECEIVER", None) is None:
                continue
            try:
                await asyncio.wait_for(
                    prepared.plugin_instance.server_name_changed(), PLUGIN_CALL_TIMEOUT_S
                )
            except Exception as e:  # noqa: BLE001 — the type only: its text may carry a credential
                logger.warning(
                    "Receiver %s could not apply the server name (%s)", name, type(e).__name__
                )

    async def _apply_settings(name: str, paths: frozenset[str]) -> None:
        try:
            await settings_changed(name, paths)
        except Exception as exc:  # noqa: BLE001 — the save already succeeded
            logger.error(
                "%s could not apply its settings (%s)", name, type(exc).__name__
            )

    @app.post("/server/config/validate")
    async def validate_config_fields(payload: Dict[str, Any]):
        """Judge staged changes without keeping any of them.

        Body is the one `PUT /server/config` takes. The answer is what the
        save would say, so the settings page can show it while the user is
        still typing.
        """
        _changes, issues = await _judge(payload)
        return {"issues": [issue.model_dump(mode="json") for issue in issues]}

    @app.put("/server/config")
    async def set_config_fields(payload: Dict[str, Any]):
        """Apply staged changes.

        Body: `{"schema_version": "...", "changes": {"<dotted.path>": value, ...}}`.
        Paths are relative to one of the three roots: `base_config.*`,
        `input_modules.<name>.*`, or `devices.<name>.*`. No `root.` or
        `.fields.` wrappers.

        Refused whole when any change draws an error, so a batch the user
        staged together never lands in halves. What was only warned about is
        applied and reported, because a client that saved without a dry run
        has nowhere else to learn of it.

        The answer names the credentials now set, as `GET /server/config`
        does, so a client can show which are saved without reading the whole
        configuration again.
        """
        started = monotonic()
        stage = "validation"
        try:
            changes, issues = await _judge(payload)
            validated = monotonic()
            stage = "commit"
            result = await _commit(changes, issues)
        except HTTPException as exc:
            logger.warning(
                "PUT /server/config HTTP %d during %s after %.1f ms",
                exc.status_code,
                stage,
                (monotonic() - started) * 1000,
            )
            raise
        finished = monotonic()
        if isinstance(result, Response):
            logger.warning(
                "PUT /server/config HTTP %d during validation after %.1f ms",
                result.status_code,
                (finished - started) * 1000,
            )
        else:
            logger.info(
                "PUT /server/config took %.1f ms (HTTP 200, validation %.1f ms, "
                "commit %.1f ms)",
                (finished - started) * 1000,
                (validated - started) * 1000,
                (finished - validated) * 1000,
            )
        return result

    async def apply_config_changes(changes: Dict[str, Any]):
        """Validate and commit changes the server makes on a user's behalf,
        such as adding a drive to a library, exactly as a save would."""
        issues = await validate_changes(changes, _config_targets())
        return await _commit(changes, issues)

    app.state.apply_config_changes = apply_config_changes

    def config_value(path: str) -> Any:
        """The saved value at ``path``, as ``GET /server/config`` sends it."""
        ok_in, _err_in, ok_dev, _err_dev = _partition_modules_and_devices()
        return build_static_values(config, ok_in, ok_dev).values.get(path)

    app.state.config_value = config_value

    async def _commit(changes: Dict[str, Any], issues: list):
        refused = blocking(issues)
        if refused:
            return JSONResponse(
                status_code=422,
                content={
                    "detail": refused[0].message,
                    "issues": [issue.model_dump(mode="json") for issue in issues],
                },
            )

        targets = _config_targets()
        staged = {}
        applied: Dict[str, Any] = {}
        committed = []
        # Reconciliation can change fields outside the request. Keep it off the live models.
        for key, value in changes.items():
            try:
                target = targets.resolve(key)
                if target.prefix not in staged:
                    staged[target.prefix] = target.model.model_copy(deep=True)
                candidate = replace(target, model=staged[target.prefix])
                reason = commit_change(candidate, key, value)
            except ConfigWriteError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
            if reason is not None:
                raise HTTPException(status_code=400, detail=reason)
            applied[key] = stored_value(candidate)
            committed.append(candidate)

        applied.update(reconcile_written(committed))
        if applied:
            pending = dict(app.state.overrides)
            for key, value in applied.items():
                store_override(pending, key, value)
            # Publish the already validated values without replacing live model references.
            updates = []
            for key in applied:
                target = targets.resolve(key)
                if any(key.startswith(parent + ".") for parent in applied):
                    continue
                owner = get_field_value(target.model, target.attrs[:-1])
                value = get_field_value(staged[target.prefix], target.attrs)
                updates.append((owner, target.attrs[-1], value))
            try:
                save_overrides(app.state.overrides_file, pending)
            except (OSError, ValueError) as exc:
                logger.error("Could not persist settings (%s)", type(exc).__name__)
                raise HTTPException(
                    status_code=500,
                    detail="Could not save settings. No changes were applied.",
                ) from None

            for owner, field, value in updates:
                setattr(owner, field, value)
            app.state.overrides.clear()
            app.state.overrides.update(pending)

        timer = getattr(app.state, "box_power_off_timer", None)
        if timer is not None and TIMER_PATHS.intersection(applied):
            timer.reset()

        router = getattr(app.state, "device_router", None)
        if router is not None and any(key.startswith("devices.") for key in applied):
            await router.resync()

        await _tell_owners(applied)
        announce_keep_playing = getattr(app.state, "announce_keep_playing", None)
        if announce_keep_playing is not None and KEEP_PLAYING in applied:
            announce_keep_playing()
        wake_update_check = getattr(app.state, "wake_update_check", None)
        if wake_update_check is not None and UPDATE_CHECK in applied:
            wake_update_check()
        receivers = getattr(app.state, "receivers", None)
        if receivers is not None:
            receivers.changed()
        plugins_touched = any(
            key.startswith(("input_modules.", "devices.")) for key in applied
        )
        republish = getattr(app.state, "republish_modules", None)
        if republish is not None and plugins_touched:
            # A setting can move what the listing shows without a report moving.
            await republish()

        queue_packages = getattr(app.state, "queue_required_packages", None)
        if queue_packages is not None and plugins_touched:
            # Now, not at a restart: a reboot or a crash restarts without asking.
            try:
                await queue_packages()
            except Exception:  # noqa: BLE001 — the save stands without the queue
                logger.exception("Could not queue the optional packages needed")

        ok_in, _err_in, ok_dev, _err_dev = _partition_modules_and_devices()
        known = build_static_values(config, ok_in, ok_dev)
        return {
            "message": "Ok",
            "schema_version": app.state.schema_version,
            "issues": [issue.model_dump(mode="json") for issue in issues],
            "secrets_set": sorted(known.secrets_set),
        }
