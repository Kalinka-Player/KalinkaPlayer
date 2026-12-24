"""MusicCast receiver discovery and settings, without a network."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from kalinka_plugin_sdk import ModuleHealthState

from kalinka_plugin_musiccast import KalinkaPluginMusiccast, module_setup, musiccast
from kalinka_plugin_musiccast.config_model import KalinkaPluginMusiccastConfig
from kalinka_plugin_musiccast.options import ReceiverOptions


def _receiver(address, name):
    return {
        "api_base_url": f"http://{address}/YamahaExtendedControl/v1/",
        "friendly_name": name,
        "model_name": "RX-A2A",
        "device_id": name.replace(" ", "").lower(),
    }


_LIVING = _receiver("192.0.2.2", "Living room")
_KITCHEN = _receiver("192.0.2.3", "Kitchen")

_FEATURES = {
    "response_code": 0,
    "zone": [
        {"id": "zone2", "input_list": ["audio2", "main_sync"]},
        {
            "id": "main",
            "input_list": [
                "hdmi1",
                "optical1",
                "line2",
                "usb_dac",
                "mc_link",
                "spotify",
                "bluetooth",
                "airplay",
                "usb",
                "tuner",
                "none",
                "optical1",
            ],
        },
    ],
}
_NAMES = {
    "response_code": 0,
    "input_list": [
        {"id": "optical1", "text": "Kalinka"},
        {"id": "line2", "text": "LINE2"},
    ],
    "zone_list": [{"id": "main", "text": "Living room"}],
}


def _values(options):
    return [option.value for option in options]


async def test_all_receivers_are_found_across_interfaces(monkeypatch):
    first = "http://192.0.2.2/desc.xml"
    second = "http://192.0.2.3/desc.xml"

    def client(iface, timeout):
        if iface == b"down":
            raise OSError()
        locations = [first, first, second] if iface == b"eth0" else [second]
        mock = MagicMock()
        mock.m_search.return_value = [{"location": loc} for loc in locations]
        return mock

    monkeypatch.setattr(musiccast, "SSDPClient", client)
    monkeypatch.setattr(
        musiccast,
        "get_network_interfaces",
        lambda: [("down", ""), ("eth0", ""), ("wlan0", "")],
    )
    monkeypatch.setattr(httpx, "get", lambda url, **kwargs: MagicMock(text=url))
    monkeypatch.setattr(
        musiccast,
        "parse_device_description",
        lambda xml, ip: {first: _LIVING, second: _KITCHEN}[xml],
    )
    assert await musiccast.find_receivers(1) == {
        "livingroom": _LIVING,
        "kitchen": _KITCHEN,
    }


async def test_wizard_discovers_before_enable_and_never_controls_an_amp(monkeypatch):
    monkeypatch.setattr(musiccast, "read_inputs", AsyncMock(return_value=[]))
    release = asyncio.Event()

    async def scan(timeout):
        await release.wait()
        return {"kitchen": _KITCHEN, "livingroom": _LIVING}

    monkeypatch.setattr(module_setup, "find_receivers", scan)
    plugin = KalinkaPluginMusiccast()
    await plugin.setup(SimpleNamespace(config=KalinkaPluginMusiccastConfig()))
    try:
        assert plugin.get_interface() is None
        assert (await plugin.get_state()).state is ModuleHealthState.DISABLED
        options = await asyncio.wait_for(plugin.resolve_options("device_id"), 0.5)
        assert _values(options) == [""]
        release.set()
        await plugin._scan
        options = await plugin.resolve_options("device_id")
        assert _values(options) == ["", "kitchen", "livingroom"]
        assert options[2].label == "Living room"
        assert "RX-A2A" in options[1].description
        with pytest.raises(KeyError):
            await plugin.resolve_options("missing")
    finally:
        await plugin.shutdown()


async def test_setup_retries_an_empty_discovery_before_caching(monkeypatch):
    scan = AsyncMock(side_effect=[{}, {"livingroom": _LIVING}])
    monkeypatch.setattr(module_setup, "find_receivers", scan)
    monkeypatch.setattr(musiccast, "read_inputs", AsyncMock(return_value=[]))
    plugin = KalinkaPluginMusiccast()
    await plugin.setup(SimpleNamespace(config=KalinkaPluginMusiccastConfig()))
    try:
        await plugin._scan
        assert _values(await plugin.resolve_options("device_id")) == ["", "livingroom"]
        assert scan.await_count == 2
    finally:
        await plugin.shutdown()


async def test_each_receivers_menu_is_ready_before_saving_a_choice(monkeypatch):
    receivers = {"kitchen": _KITCHEN, "livingroom": _LIVING}
    monkeypatch.setattr(
        module_setup, "find_receivers", AsyncMock(return_value=receivers)
    )

    async def read(client, url):
        if url == _LIVING["api_base_url"]:
            return musiccast.zone_options(_FEATURES, _NAMES)
        return musiccast.zone_options(
            {"zone": [{"id": "main", "input_list": ["audio1", "mc_link"]}]}, {}
        )

    monkeypatch.setattr(musiccast, "read_inputs", read)
    plugin = KalinkaPluginMusiccast()
    config = KalinkaPluginMusiccastConfig(device_id="livingroom")
    await plugin.setup(SimpleNamespace(config=config))
    try:
        await plugin._scan
        auto, kitchen, living = await plugin.resolve_options("device_id")
        assert auto.child_options == []
        assert _values(kitchen.child_options[0].child_options) == ["audio1"]
        assert _values(living.child_options) == ["main", "zone2"]
        assert _values(living.child_options[1].child_options) == ["audio2"]
        assert (
            await plugin.resolve_options("connected_input")
            == living.child_options[0].child_options
        )
        candidate = config.model_copy(update={"enabled": True, "device_id": "kitchen"})
        issues = await plugin.validate_config(candidate, frozenset({"device_id"}))
        assert [i.path for i in issues] == ["connected_input"]
        candidate.connected_input = "audio1"
        assert not await plugin.validate_config(
            candidate, frozenset({"device_id", "connected_input"})
        )
        assert config.device_id == "livingroom"
    finally:
        await plugin.shutdown()


async def test_automatic_selection_does_not_guess_between_rooms(monkeypatch):
    scan = AsyncMock(return_value={"livingroom": _LIVING, "kitchen": _KITCHEN})
    monkeypatch.setattr(musiccast, "find_receivers", scan)
    monkeypatch.setattr(musiccast, "read_inputs", AsyncMock(return_value=[]))
    plugin = KalinkaPluginMusiccast()
    context = SimpleNamespace(
        config=KalinkaPluginMusiccastConfig(enabled=True),
        emitter=MagicMock(),
        listener=MagicMock(),
    )
    await plugin.setup(context)
    try:
        device = plugin.get_interface()
        await asyncio.sleep(0)
        assert device.base_url is None and not device.ready
        assert (await plugin.get_state()).state is ModuleHealthState.WARNING
        assert len(await plugin.resolve_options("device_id")) == 3
    finally:
        await plugin.shutdown()


@pytest.mark.parametrize("named", [True, False])
async def test_inputs_follow_the_saved_receivers_zone_with_optional_labels(named):
    config = KalinkaPluginMusiccastConfig(device_id="livingroom")
    options = ReceiverOptions(config)

    def respond(request):
        assert request.url.host == "192.0.2.2"
        if request.url.path.endswith("/system/getFeatures"):
            return httpx.Response(200, json=_FEATURES)
        assert request.url.path.endswith("/system/getNameText")
        return httpx.Response(200 if named else 404, json=_NAMES)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        options.zones["livingroom"] = await musiccast.read_inputs(
            client, _LIVING["api_base_url"]
        )

    zones = options.choices("zone_name")
    assert _values(zones) == ["main", "zone2"]
    assert zones[0].label == ("Living room (MAIN)" if named else "MAIN")
    inputs = options.choices("connected_input")
    assert _values(inputs) == ["hdmi1", "optical1", "line2", "usb_dac"]
    assert inputs[1].label == ("Kalinka (OPTICAL 1)" if named else "OPTICAL 1")
    config.zone_name = "zone2"
    assert _values(options.choices("connected_input")) == ["audio2"]


async def test_offline_receiver_never_shows_another_rooms_inputs():
    config = KalinkaPluginMusiccastConfig(
        device_id="livingroom", connected_input="custom"
    )
    options = ReceiverOptions(config)
    options.discovered({"kitchen": _KITCHEN})
    options.zones["kitchen"] = musiccast.zone_options(_FEATURES, _NAMES)
    assert options.choices("connected_input") == []
    assert options.choices("zone_name") == []
    assert options.choices("device_id")[-1].label == "Receiver offline"
    assert config.connected_input == "custom"


async def test_rediscovery_follows_an_id_and_never_reuses_its_old_address(monkeypatch):
    moved = dict(_LIVING, api_base_url="http://192.0.2.33/YamahaExtendedControl/v1/")
    other = dict(_KITCHEN, api_base_url=_LIVING["api_base_url"])
    scan = AsyncMock(
        side_effect=[
            {"livingroom": _LIVING},
            {"kitchen": other},
            {"livingroom": moved, "kitchen": other},
        ]
    )
    monkeypatch.setattr(musiccast, "find_receivers", scan)
    device = musiccast.KalinkaPluginMusiccastDevice(
        KalinkaPluginMusiccastConfig(device_id="livingroom"), MagicMock(), MagicMock()
    )
    device.get_ready = AsyncMock()
    try:
        assert await device.run_discovery()
        assert device.base_url == _LIVING["api_base_url"]
        assert not await device.run_discovery()
        device.get_ready.assert_awaited_once()
        assert await device.run_discovery()
        assert device.base_url == moved["api_base_url"]
    finally:
        await device.terminate()


async def test_old_firmware_uses_udn_and_never_the_network_address(monkeypatch):
    monkeypatch.setattr(musiccast, "get_network_interfaces", lambda: [("eth0", "")])
    legacy = dict(_KITCHEN, device_id=None, udn="uuid:legacy")
    monkeypatch.setattr(
        musiccast,
        "discover_musiccast_devices",
        lambda *a: [legacy, dict(_LIVING, device_id=None)],
    )
    assert await musiccast.find_receivers(1) == {"uuid:legacy": legacy}


def test_legacy_ip_does_not_authorize_a_different_receiver():
    config = KalinkaPluginMusiccastConfig(device_addr="192.0.2.2")
    assert config.device_id == "select-receiver"
    assert "device_addr" not in config.model_dump()
    assert (
        KalinkaPluginMusiccastConfig(
            device_addr="192.0.2.2", device_id="livingroom"
        ).device_id
        == "livingroom"
    )
