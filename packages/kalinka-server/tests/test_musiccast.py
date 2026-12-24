"""Discover and validate receiver settings before enabling the plugin."""

import httpx
import pytest

from kalinka_plugin_musiccast import KalinkaPluginMusiccast, module_setup
from kalinka_server import player_setup, server
from kalinka_server.config_model import KalinkaConfig
from tests.app_harness import isolate_app, running


@pytest.fixture
async def receiver(tmp_path, monkeypatch):
    isolate_app(monkeypatch, tmp_path)
    monkeypatch.setattr(
        player_setup.modules,
        "_scan_entry_points",
        lambda: iter([("musiccast", KalinkaPluginMusiccast)]),
    )

    async def scan(timeout):
        return {
            "YAMAHA000042": {
                "device_id": "YAMAHA000042",
                "friendly_name": "Living room",
                "model_name": "RX-A2A",
                "api_base_url": "http://192.0.2.42/YamahaExtendedControl/v1/",
            }
        }

    monkeypatch.setattr(module_setup, "find_receivers", scan)
    send = httpx.AsyncClient.send
    commands = []

    async def yamaha(self, request, **kwargs):
        if request.url.host != "192.0.2.42":
            return await send(self, request, **kwargs)
        endpoint = request.url.path.removeprefix("/YamahaExtendedControl/v1/")
        data = {"response_code": 0}
        if endpoint == "system/getFeatures":
            data["zone"] = [
                {"id": "main", "input_list": ["hdmi1", "optical1", "mc_link"]}
            ]
        elif endpoint == "system/getNameText":
            data["input_list"] = [{"id": "optical1", "text": "Streamer"}]
        else:
            commands.append(endpoint)
        return httpx.Response(200, request=request, json=data)

    monkeypatch.setattr(httpx.AsyncClient, "send", yamaha)
    app = await server.create_app(str(tmp_path / "overrides.json"), KalinkaConfig(), {})
    async with running(app) as client:
        plugin = player_setup.modules.prepared_devices["musiccast"].plugin_instance
        await plugin._scan
        yield app, client
        assert not commands


async def test_wizard_returns_the_receivers_zones_and_sockets(receiver):
    _, client = receiver
    options = (await client.get("/server/config")).json()["enum_options"]
    choice = options["devices.musiccast.device_id"][1]
    assert choice["value"] == "YAMAHA000042"
    assert "192.0.2.42" not in str(choice)
    [zone] = choice["child_options"]
    assert zone["value"] == "main"
    assert zone["child_options"] == options["devices.musiccast.connected_input"]
    assert [o["label"] for o in options["devices.musiccast.connected_input"]] == [
        "HDMI 1",
        "Streamer (OPTICAL 1)",
    ]


async def test_reject_unavailable_socket_before_saving(receiver):
    app, client = receiver
    response = await client.post(
        "/server/config/validate",
        json={
            "schema_version": app.state.schema_version,
            "changes": {
                "devices.musiccast.enabled": True,
                "devices.musiccast.device_id": "YAMAHA000042",
                "devices.musiccast.connected_input": "av7",
            },
        },
    )
    assert response.status_code == 200
    [issue] = response.json()["issues"]
    assert issue["path"] == "devices.musiccast.connected_input"
    assert issue["severity"] == "error"
