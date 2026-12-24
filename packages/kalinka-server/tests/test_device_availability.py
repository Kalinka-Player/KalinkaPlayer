"""Delegated volume follows device availability without a renderer switch."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest
from pydantic import Field

from kalinka_plugin_sdk import DeviceVolume, ModuleHealthState, ModuleState, paths
from kalinka_plugin_sdk.datamodel import PlaybackState, PlayerStateEnum
from kalinka_plugin_sdk.events import PlaybackStateChangedEvent
from kalinka_plugin_sdk.ext_device import SupportedFunction
from kalinka_plugin_sdk.ext_device_events import (
    DevicePowerStateChangedEvent,
    ExtDeviceEventType,
    ExtDeviceState,
    VolumeChangedEvent,
)
from kalinka_plugin_sdk.module_config import ModuleConfig
from kalinka_plugin_sdk.plugin import OutputDevicePlugin
from kalinka_server import player_setup, server
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.output_device_router import OutputDeviceRouter
from kalinka_server.playqueue import PlayQueueImpl
from kalinka_server.renderer_config import RendererConfigService
from kalinka_server.renderer_prefs import RendererPreferences
from kalinka_server.renderer_sessions import SessionVolumePolicy
from kalinka_server.replaygain import ReplayGainController
from tests.app_harness import isolate_app, running
from tests.sim_renderer import SimRenderer


class _Config(ModuleConfig):
    name: str = Field(default="delegate", frozen=True, exclude=True)
    enabled: bool = True
    connected_input: str = "one"


class _Delegate(OutputDevicePlugin):
    """A controllable output whose live health can change after setup."""

    PLUGIN_ID = "delegate"
    CONFIG_MODEL = _Config
    REQUIRES_SDK = ">=3,<4"
    health = ModuleHealthState.READY
    fail_setup = False

    async def setup(self, context):
        if self.fail_setup:
            raise RuntimeError("Device unavailable")
        self.emitter = context.emitter
        self.connected_input = context.config.connected_input
        self.powered = False
        self.switched_on = asyncio.Event()
        self.switched_off = asyncio.Event()
        self.volume_reads = 0
        self.emitter.set_initial_state(
            ExtDeviceState(power_on=self.powered, volume=await self.get_volume())
        )

    def get_interface(self):
        return self

    async def get_state(self):
        return ModuleState(state=self.health)

    async def get_volume(self):
        self.volume_reads += 1
        return DeviceVolume(max_volume=100, current_volume=70, supported=True)

    async def set_volume(self, volume):
        pass

    async def power_on(self):
        self.powered = True
        self.switched_on.set()
        self.emitter.dispatch(DevicePowerStateChangedEvent(power_on=True))

    async def power_off(self):
        self.powered = False
        self.switched_off.set()
        self.emitter.dispatch(DevicePowerStateChangedEvent(power_on=False))

    async def is_power_on(self):
        return self.powered

    def supported_functions(self):
        return [
            SupportedFunction.GET_VOLUME,
            SupportedFunction.SET_VOLUME,
            SupportedFunction.IS_POWER_ON,
            SupportedFunction.POWER_ON,
            SupportedFunction.POWER_OFF,
        ]


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    isolate_app(monkeypatch, tmp_path)
    prefs = RendererPreferences(str(Path(paths.state_dir()) / "renderers.json"))
    prefs.set_selected("renderer", "Living room")
    prefs.set_volume_control("renderer", "delegate")
    monkeypatch.setattr(
        player_setup.modules,
        "_scan_entry_points",
        lambda: iter([(_Delegate.PLUGIN_ID, _Delegate)]),
    )
    monitor = OutputDeviceRouter.monitor

    async def fast_monitor(self):
        await monitor(self, interval_s=0.01)

    monkeypatch.setattr(OutputDeviceRouter, "monitor", fast_monitor)
    return tmp_path


async def _app(tmp_path, overrides=None):
    return await server.create_app(
        str(tmp_path / "overrides.json"), KalinkaConfig(), overrides or {}
    )


def _volume(app):
    return app.state.player_context.ext_device_eventbus.get_snapshot().volume


async def _wait_volume(app, supported):
    bus = app.state.player_context.ext_device_eventbus
    async with bus.stream(list(ExtDeviceEventType)) as events:
        async with asyncio.timeout(2):
            async for _ in events:
                if _volume(app).supported is supported:
                    return


@pytest.mark.parametrize(
    "availability", ["missing", "disabled", "error", "warning", "ready"]
)
async def test_startup_reports_only_an_available_delegate(
    isolated, monkeypatch, availability
):
    if availability == "missing":
        monkeypatch.setattr(
            player_setup.modules, "_scan_entry_points", lambda: iter(())
        )
    elif availability == "error":
        monkeypatch.setattr(_Delegate, "fail_setup", True)
    elif availability == "warning":
        monkeypatch.setattr(_Delegate, "health", ModuleHealthState.WARNING)
    overrides = (
        {"devices.delegate.enabled": False} if availability == "disabled" else {}
    )
    app = await _app(isolated, overrides)
    startup_volume = _volume(app)
    async with running(app):
        assert startup_volume.supported is (availability == "ready")
        assert _volume(app).supported is (availability == "ready")
        if availability == "ready":
            assert _volume(app).current_volume == 70
        else:
            assert app.state.device_router.current() is None
        assert app.state.device_router.session_volume_policy(
            "renderer"
        ) == SessionVolumePolicy(force_fixed_output=True)


async def test_bus_starts_unsupported_before_plugins_report(isolated, monkeypatch):
    initial = []

    def scan():
        initial.append(
            player_setup.modules.player_context.ext_device_eventbus.get_snapshot()
        )
        return iter(())

    monkeypatch.setattr(player_setup.modules, "_scan_entry_points", scan)
    app = await _app(isolated)
    async with running(app):
        assert len(initial) == 1
        assert initial[0].volume.supported is False


@pytest.mark.parametrize(
    "health",
    [ModuleHealthState.ERROR, ModuleHealthState.WARNING, ModuleHealthState.DISABLED],
)
async def test_live_health_loss_and_recovery_reach_existing_clients(isolated, health):
    app = await _app(isolated)
    async with running(app):
        plugin = player_setup.modules.prepared_devices["delegate"].plugin_instance
        plugin.health = health
        await _wait_volume(app, False)
        assert app.state.device_router.current() is None

        plugin.emitter.dispatch(VolumeChangedEvent(volume=await plugin.get_volume()))
        plugin.emitter.set_initial_state(
            ExtDeviceState(power_on=True, volume=await plugin.get_volume())
        )
        assert _volume(app).supported is False

        plugin.health = ModuleHealthState.READY
        await _wait_volume(app, True)
        assert _volume(app).current_volume == 70
        assert app.state.device_router.current() is plugin
        assert app.state.renderer_registry.active_id() == "renderer"
    assert app.state.device_router_task.cancelled()


async def test_removing_and_restoring_delegate_updates_volume(isolated):
    app = await _app(isolated)
    async with running(app):
        prepared = player_setup.modules.prepared_devices.pop("delegate")
        await _wait_volume(app, False)
        prepared.plugin_instance.emitter.dispatch(
            VolumeChangedEvent(volume=await prepared.plugin_instance.get_volume())
        )
        assert _volume(app).supported is False
        player_setup.modules.prepared_devices["delegate"] = prepared
        await _wait_volume(app, True)


async def test_config_disable_and_reenable_resync_before_returning(isolated):
    app = await _app(isolated)
    async with running(app) as client:
        app.state.device_router_task.cancel()
        await asyncio.gather(app.state.device_router_task, return_exceptions=True)
        for enabled in (False, True):
            response = await client.put(
                "/server/config",
                json={
                    "schema_version": app.state.schema_version,
                    "changes": {"devices.delegate.enabled": enabled},
                },
            )
            assert response.status_code == 200, response.text
            assert _volume(app).supported is enabled


@pytest.mark.parametrize("state", [PlayerStateEnum.PLAYING, PlayerStateEnum.BUFFERING])
@pytest.mark.parametrize("auto_on", [True, False])
async def test_input_change_reapplies_power_without_standby_or_stopping_playback(
    isolated, monkeypatch, state, auto_on
):
    app = await _app(isolated)
    app.state.config.device_automation.auto_power_on = auto_on
    async with running(app) as client:
        context = app.state.player_context
        stop = AsyncMock()
        monkeypatch.setattr(context.playqueue, "stop", stop)
        playback = PlaybackState(state=state)
        monkeypatch.setattr(
            context.playqueue, "get_playback_state", AsyncMock(return_value=playback)
        )
        old = app.state.device_router.current()
        old.powered = not auto_on
        context.playqueue_eventbus.dispatch(PlaybackStateChangedEvent(state=playback))
        async with asyncio.timeout(2):
            while server.internal_modules.device_automation._in_use_device is not old:
                await asyncio.sleep(0.01)
        assert old.powered

        response = await client.put(
            "/server/config",
            json={
                "schema_version": app.state.schema_version,
                "changes": {"devices.delegate.connected_input": "two"},
            },
        )
        assert response.status_code == 200, response.text
        new = app.state.device_router.current()
        assert new is not old and new.connected_input == "two"
        assert old.powered
        assert not old.switched_off.is_set()
        async with asyncio.timeout(2):
            while server.internal_modules.device_automation._in_use_device is not new:
                await asyncio.sleep(0.01)
        assert new.switched_on.is_set() == auto_on
        stop.assert_not_awaited()


async def test_failed_plugin_update_leaves_the_playing_amp_on(isolated):
    app = await _app(isolated)
    async with running(app):
        amp = app.state.device_router.current()
        app.state.player_context.playqueue_eventbus.dispatch(
            PlaybackStateChangedEvent(
                state=PlaybackState(state=PlayerStateEnum.PLAYING)
            )
        )
        await asyncio.wait_for(amp.switched_on.wait(), 2)
        await app.state.plugin_lifecycle.suspend("delegate")
        await app.state.plugin_lifecycle.abandon("delegate", "Update failed")
        assert amp.powered
        assert not amp.switched_off.is_set()


async def test_a_late_delegate_powers_on_for_playback_already_under_way(
    isolated, monkeypatch
):
    monkeypatch.setattr(_Delegate, "health", ModuleHealthState.WARNING)
    app = await _app(isolated)
    async with running(app):
        plugin = player_setup.modules.prepared_devices["delegate"].plugin_instance
        app.state.player_context.playqueue_eventbus.dispatch(
            PlaybackStateChangedEvent(state=PlaybackState(state=PlayerStateEnum.PLAYING))
        )
        await asyncio.sleep(0.05)
        assert not plugin.powered
        plugin.health = ModuleHealthState.READY
        await asyncio.wait_for(plugin.switched_on.wait(), 2)


async def test_tone_powers_only_its_renderers_delegate_after_claiming_it(isolated):
    app = await _app(isolated)
    async with running(app) as client:
        registry, sessions = app.state.renderer_registry, app.state.renderer_sessions
        target = SimRenderer(registry, sessions, renderer_id="renderer")
        other = SimRenderer(registry, sessions, renderer_id="other")
        target.connect()
        other.connect()
        amp = app.state.device_router.current()
        response = await client.post("/server/test_tone", json={"renderer_id": "other"})
        assert response.status_code == 200
        assert not amp.powered

        registry.select("other")
        target.accept = False
        payload = {"renderer_id": "renderer", "channel": "left"}
        response = await client.post("/server/test_tone", json=payload)
        assert response.status_code == 409
        assert not amp.powered

        target.accept = True
        response = await client.post("/server/test_tone", json=payload)
        assert response.status_code == 200
        assert amp.powered
        assert registry.active_id() == "other"
        assert target.commands[-1].set_source.source.uri.endswith("left.flac")


@pytest.mark.parametrize("auto_on, already_on", [(True, True), (False, False)])
async def test_tone_respects_existing_power_and_auto_power_preference(
    isolated, monkeypatch, auto_on, already_on
):
    app = await _app(isolated)
    registry, sessions = app.state.renderer_registry, app.state.renderer_sessions
    target = SimRenderer(registry, sessions, "renderer")
    target.connect()
    amp = app.state.device_router.current()
    amp.powered = already_on
    app.state.config.device_automation.auto_power_on = auto_on
    power_on = AsyncMock()
    monkeypatch.setattr(amp, "power_on", power_on)
    # Keep the queue's startup STOPPED and its existing standby timer elsewhere.
    other = SimRenderer(registry, sessions, "other")
    other.connect()
    registry.select("other")
    async with running(app) as client:
        response = await client.post(
            "/server/test_tone", json={"renderer_id": "renderer"}
        )
        assert response.status_code == 200
        power_on.assert_not_awaited()
        await app.state.test_tone.shutdown()
        assert "delegate" not in server.internal_modules.device_automation._auto_off_tasks


async def test_power_follows_the_serving_renderers_mapping_in_both_directions(
    isolated, monkeypatch
):
    monkeypatch.setattr(PlayQueueImpl, "reopen_output", AsyncMock())
    app = await _app(isolated)
    async with running(app) as client:
        registry, sessions = app.state.renderer_registry, app.state.renderer_sessions
        for renderer_id in ("renderer", "other"):
            SimRenderer(registry, sessions, renderer_id=renderer_id).connect()

        async def assign(renderer_id, name):
            response = await client.put(
                f"/renderer/{renderer_id}/config",
                json={"changes": {"core.output.device_module": name}},
            )
            assert response.status_code == 200, response.text

        amp = app.state.device_router.current()
        app.state.player_context.playqueue_eventbus.dispatch(
            PlaybackStateChangedEvent(state=PlaybackState(state=PlayerStateEnum.PLAYING))
        )
        await asyncio.wait_for(amp.switched_on.wait(), 2)
        amp.switched_on.clear()
        await assign("other", "delegate")
        await assign("other", "")
        assert amp.powered
        await assign("renderer", "")
        assert not amp.powered
        await assign("renderer", "delegate")
        await asyncio.wait_for(amp.switched_on.wait(), 2)
        assert amp.powered


@pytest.mark.parametrize("reload", [True, False])
@pytest.mark.parametrize("already_on", [True, False])
async def test_only_unloading_an_amp_woken_by_the_test_sends_standby(
    isolated, reload, already_on
):
    app = await _app(isolated)
    registry, sessions = app.state.renderer_registry, app.state.renderer_sessions
    SimRenderer(registry, sessions, "renderer").connect()
    amp = app.state.device_router.current()
    amp.powered = already_on
    SimRenderer(registry, sessions, "other").connect()
    registry.select("other")
    async with running(app) as client:
        response = await client.post(
            "/server/test_tone", json={"renderer_id": "renderer"}
        )
        assert response.status_code == 200
        assert amp.powered
        change = {"connected_input": "two"} if reload else {"enabled": False}
        response = await client.put(
            "/server/config",
            json={
                "schema_version": app.state.schema_version,
                "changes": {f"devices.delegate.{k}": v for k, v in change.items()},
            },
        )
        assert response.status_code == 200
        assert amp.powered == (reload or already_on)
        await app.state.test_tone.shutdown()
        timers = server.internal_modules.device_automation._auto_off_tasks
        assert ("delegate" in timers) == (reload and not already_on)


@pytest.mark.parametrize("timed_out", [False, True])
async def test_both_channels_share_one_wake_and_wait_for_power(
    isolated, monkeypatch, timed_out
):
    app = await _app(isolated)
    app.state.config.device_automation.auto_off_timeout_seconds = 1
    sim = SimRenderer(
        app.state.renderer_registry, app.state.renderer_sessions, "renderer"
    )
    sim.connect()
    amp = app.state.device_router.current()
    requested = asyncio.Event()
    monkeypatch.setattr("kalinka_server.device_automation._WAKE_TIMEOUT_S", 0.02)

    async def request_power():
        requested.set()
        if timed_out:
            await asyncio.Event().wait()

    wake = AsyncMock(side_effect=request_power)
    monkeypatch.setattr(amp, "power_on", wake)
    async with running(app) as client:
        async with asyncio.timeout(4):
            left = asyncio.create_task(
                client.post("/server/test_tone", json={"channel": "left"})
            )
            await requested.wait()
            await asyncio.sleep(0.05)
            assert not any(command.HasField("set_source") for command in sim.commands)
            amp.powered = True
            assert (await left).status_code == 200
            right = await client.post("/server/test_tone", json={"channel": "right"})
            assert right.status_code == 200
            wake.assert_awaited_once()
            sim.finish_current()
            assert sim.current == "right"
            assert not amp.switched_off.is_set()
            sim.finish_current()
            await amp.switched_off.wait()


async def test_a_changed_mapping_reopens_the_output(isolated, monkeypatch):
    reopen = AsyncMock()
    monkeypatch.setattr(PlayQueueImpl, "reopen_output", reopen)
    app = await _app(isolated)
    async with running(app) as client:
        registry, sessions = app.state.renderer_registry, app.state.renderer_sessions
        SimRenderer(registry, sessions, renderer_id="renderer").connect()
        response = await client.put(
            "/renderer/renderer/config",
            json={"changes": {"core.output.device_module": ""}},
        )

    assert response.status_code == 200, response.text
    reopen.assert_awaited_once_with("renderer")


@pytest.mark.parametrize("mode, resumes", [("software", True), ("fixed", False)])
async def test_a_track_silenced_for_a_volume_mode_resumes_below_full_level(
    isolated, monkeypatch, mode, resumes
):
    """ReplayGain silences the track before the renderer hears of the mode, so
    the renderer has no interruption of its own to report."""
    halt, resume = AsyncMock(return_value=5000), AsyncMock()
    monkeypatch.setattr(PlayQueueImpl, "halt_for_setting", halt)
    monkeypatch.setattr(PlayQueueImpl, "resume_from", resume)

    @asynccontextmanager
    async def silencing(_self, _renderer_id, _mode, stop):
        await stop()
        yield

    monkeypatch.setattr(ReplayGainController, "changing_volume_mode", silencing)
    app = await _app(isolated)
    async with running(app) as client:
        renderer = SimRenderer(
            app.state.renderer_registry,
            app.state.renderer_sessions,
            renderer_id="renderer",
        )
        monkeypatch.setattr(
            RendererConfigService,
            "update",
            AsyncMock(return_value={"outcomes": []}),
        )
        renderer.connect()
        response = await client.put(
            "/renderer/renderer/config",
            json={"changes": {"output.volume_mode": mode}},
        )

    assert response.status_code == 200, response.text
    halt.assert_awaited_once_with("renderer")
    assert resume.await_args_list == ([call(5000)] if resumes else [])


async def test_health_probe_failure_can_recover(isolated, monkeypatch):
    app = await _app(isolated)
    async with running(app):
        plugin = player_setup.modules.prepared_devices["delegate"].plugin_instance
        probe = AsyncMock(side_effect=RuntimeError("offline"))
        monkeypatch.setattr(plugin, "get_state", probe)
        await _wait_volume(app, False)
        probe.side_effect = None
        probe.return_value = ModuleState(state=ModuleHealthState.READY)
        await _wait_volume(app, True)


async def test_a_removed_delegate_cannot_publish_an_inflight_recovery(
    isolated, monkeypatch
):
    app = await _app(isolated)
    async with running(app):
        app.state.device_router_task.cancel()
        await asyncio.gather(app.state.device_router_task, return_exceptions=True)
        prepared = player_setup.modules.prepared_devices["delegate"]
        plugin = prepared.plugin_instance
        plugin.health = ModuleHealthState.ERROR
        await app.state.device_router.resync()
        assert _volume(app).supported is False

        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_volume():
            entered.set()
            await release.wait()
            return DeviceVolume(max_volume=100, current_volume=70, supported=True)

        monkeypatch.setattr(plugin, "get_volume", delayed_volume)
        plugin.health = ModuleHealthState.READY
        resync = asyncio.create_task(app.state.device_router.resync())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            del player_setup.modules.prepared_devices["delegate"]
            release.set()
            await asyncio.wait_for(resync, timeout=2)
            assert _volume(app).supported is False
        finally:
            release.set()
            await resync
            player_setup.modules.prepared_devices["delegate"] = prepared


async def test_enabling_a_plugin_that_never_started_sets_it_up(isolated):
    app = await _app(isolated, {"devices.delegate.enabled": False})
    async with running(app) as client:
        assert app.state.device_router.current() is None
        response = await client.put(
            "/server/config",
            json={
                "schema_version": app.state.schema_version,
                "changes": {"devices.delegate.enabled": True},
            },
        )
        assert response.status_code == 200, response.text
        assert app.state.device_router.current() is not None
        await _wait_volume(app, True)


async def test_unchanged_health_does_not_reread_volume_or_publish(
    isolated, monkeypatch
):
    app = await _app(isolated)
    async with running(app):
        plugin = player_setup.modules.prepared_devices["delegate"].plugin_instance
        reads = plugin.volume_reads
        bus = app.state.player_context.ext_device_eventbus
        publish = Mock(wraps=bus.set_initial_state)
        monkeypatch.setattr(bus, "set_initial_state", publish)
        await app.state.device_router.resync(only_if_changed=True)
        assert plugin.volume_reads == reads
        publish.assert_not_called()
        assert bus.get_snapshot().volume.current_volume == 70


async def test_the_modules_page_and_the_router_read_one_answer(isolated):
    app = await _app(isolated)
    async with running(app) as client:
        app.state.device_router_task.cancel()
        await asyncio.gather(app.state.device_router_task, return_exceptions=True)
        plugin = player_setup.modules.prepared_devices["delegate"].plugin_instance
        plugin.health = ModuleHealthState.ERROR

        await player_setup.modules.refresh_health()
        devices = (await client.get("/server/modules")).json()["devices"]

        assert next(d for d in devices if d["name"] == "delegate")["state"] == "error"
        assert app.state.device_router.current() is None
