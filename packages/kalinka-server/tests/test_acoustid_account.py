"""The library account as a settings client sees it, through the running server."""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from multiprocessing.connection import Connection
from unittest.mock import Mock

from kalinka_plugin_localfiles import acoustid_link, config_model, module_setup
from kalinka_plugin_localfiles.module_setup import KalinkaPluginLocalFiles
from kalinka_plugin_sdk import paths
from kalinka_server import server
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.config_overrides import load_overrides
from kalinka_server.player_setup import modules
from tests.app_harness import isolate_app, running

PREFIX = "input_modules.localfiles."
SETTINGS = PREFIX + "enricher.plugins.acoustid."
ACTION = SETTINGS + "account"
STATUS = PREFIX + "acoustid.status_view"
USER = "linked-do-not-log"
APP = "application-do-not-log"


async def test_linking_through_settings(monkeypatch, tmp_path, caplog):
    isolate_app(monkeypatch, tmp_path)
    for path in (paths.state_dir(), paths.media_dir()):
        os.makedirs(path, exist_ok=True)
    monkeypatch.setattr(
        modules,
        "_scan_entry_points",
        lambda: iter([("localfiles", KalinkaPluginLocalFiles)]),
    )
    monkeypatch.setattr(module_setup, "SmbHostDiscovery", Mock)
    monkeypatch.setattr(config_model, "_APPLICATION_KEY", APP)
    monkeypatch.setattr(acoustid_link, "_POLL_SECONDS", 0.03)
    monkeypatch.setattr(
        module_setup, "shutil", Mock(which=Mock(return_value="/usr/bin/fpcalc"))
    )
    readers = []

    def process(*, target, args, kwargs):
        reader = kwargs["account_reader"]
        readers.append(Connection(os.dup(reader.fileno()), writable=False))
        worker = Mock()
        worker.is_alive.return_value = True
        worker.terminate.side_effect = lambda: setattr(
            worker.is_alive, "return_value", False
        )
        return worker

    monkeypatch.setattr(module_setup.multiprocessing, "Process", process)
    link = {
        "code": "ABCD-4567",
        "url": "https://acoustid.org/link?code=ABCD-4567",
        "expires": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
    }
    state = "pending"

    def post(url, **kwargs):
        body = {"status": "ok"}
        if url.endswith("request_link"):
            body["user"] = {"apikey": USER, "link": link}
        else:
            body["key"] = {"state": state}
        return Mock(status_code=200, json=lambda: body)

    send = Mock(side_effect=post)
    monkeypatch.setattr(acoustid_link.requests, "post", send)
    filename = str(tmp_path / "overrides.json")
    app = await server.create_app(filename, KalinkaConfig(), {})
    async with running(app) as client, asyncio.timeout(8):
        invalid = {"changes": {SETTINGS + "pending_link": USER}}
        assert (await client.put("/server/config", json=invalid)).status_code == 422
        connect = {"changes": {ACTION: "Connect to AcoustID"}}
        answer = await client.post("/server/config/validate", json=connect)
        assert answer.json()["issues"] == []
        send.assert_not_called()
        answer = await client.put("/server/config", json=connect)
        assert answer.status_code == 200
        pending = await client.get("/server/config")
        assert link["url"] in pending.json()["values"][STATUS]
        assert pending.json()["values"][ACTION] == "No change"
        assert SETTINGS + "user_key" not in pending.json()["secrets_set"]
        assert USER in load_overrides(filename)[SETTINGS + "pending_link"]
        assert not readers[0].poll()
        state = "approved"
        while not readers[0].poll():
            await asyncio.sleep(0.01)
        assert readers[0].recv_bytes().decode() == USER
        linked = await client.get("/server/config")
        assert "Connected to AcoustID" in linked.json()["values"][STATUS]
        assert SETTINGS + "user_key" in linked.json()["secrets_set"]
        assert load_overrides(filename)[SETTINGS + "user_key"] == USER
        for secret in (APP, USER):
            assert secret not in pending.text + linked.text + answer.text + caplog.text
            assert secret not in (tmp_path / "overrides.json").read_text()
        answer = await client.put(
            "/server/config", json={"changes": {ACTION: "Disconnect from AcoustID"}}
        )
        assert answer.status_code == 200
        assert len(readers) == 1
        assert readers[0].poll() and readers[0].recv_bytes() == b""
        assert SETTINGS + "user_key" not in answer.json()["secrets_set"]
        assert USER not in str(load_overrides(filename))
        readers[0].close()
