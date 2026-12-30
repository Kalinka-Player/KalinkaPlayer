"""``/server/config`` writes to a list of records holding credentials.

Contract:

* An app writes back the entries it read, which never carry a credential.
  When an edit points a share at another server, port or user, the saved
  password cannot go with it: the dry run and the save both answer with an
  error at that password's own path, and the save keeps nothing.
* A password the app sends, even an empty one, is what it asked for and is
  not reported; nor is one the edit keeps.
* A save answers with the resulting ``secrets_set``, as ``GET`` builds it.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kalinka_plugin_sdk.receiver_control import ReceiverDescriptor
from kalinka_plugin_localfiles.config_model import (
    AccountSignIn,
    LocalFilesConfig,
    SmbLocation,
    SmbSource,
)
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.config_route import register_config_routes
from kalinka_server.options_registry import OptionsRegistry
from kalinka_server.player_setup import ModuleHealthState

SECRET = "hunter2-do-not-log"
_SOURCES = "input_modules.localfiles.music_sources"


@dataclass
class _Prepared:
    plugin_context: Any
    health_state: ModuleHealthState = ModuleHealthState.READY
    error_message: str | None = None
    plugin_instance: Any = None
    plugin_class: Any = None
    mounted: bool = True

    @property
    def set_up(self) -> bool:
        return self.mounted and self.health_state == ModuleHealthState.READY


def _share(id: str) -> SmbSource:
    return SmbSource(
        id=id,
        location=SmbLocation(host=f"{id}.local", path="music"),
        authentication=AccountSignIn(username="media", password=SECRET),
    )


@pytest.fixture
def library():
    return LocalFilesConfig(
        music_sources=[_share("nas"), _share("den"), _share("attic")]
    )


@pytest.fixture
def client(tmp_path, library):
    return _client(tmp_path, library)


@pytest.mark.parametrize("delay, visible", [(0.001, False), (1.5, True)])
def test_only_slow_settings_reads_reach_the_normal_log(
    client, monkeypatch, caplog, delay, visible
):
    times = iter([0, 0.01, 0.01 + delay, 0.02 + delay])
    monkeypatch.setattr("kalinka_server.config_route.monotonic", lambda: next(times))
    with caplog.at_level("INFO", logger="config_route"):
        assert client.get("/server/config").status_code == 200
    assert ("GET /server/config took" in caplog.text) is visible
    if visible:
        assert "values 1500.0 ms" in caplog.text
    assert SECRET not in caplog.text


def _client(
    tmp_path, library, instance=None, settings_changed=None, plugin_class=None,
    restart_paths=frozenset(),
):
    app = FastAPI()
    app.state.config = KalinkaConfig()
    app.state.schema_version = "1"
    app.state.dynamic_paths = frozenset()
    app.state.readonly_paths = frozenset()
    app.state.restart_paths = restart_paths
    app.state.page_banners = []
    app.state.dynamic_field_registry = {}
    app.state.options_registry = OptionsRegistry()
    app.state.overrides = {}
    app.state.overrides_file = str(tmp_path / "overrides.json")
    modules = SimpleNamespace(
        prepared_input_modules={
            "localfiles": _Prepared(
                SimpleNamespace(config=library),
                plugin_instance=instance,
                plugin_class=plugin_class,
            )
        },
        prepared_devices={},
    )
    app.state.modules = modules
    register_config_routes(
        app, app.state.config, modules, settings_changed=settings_changed or AsyncMock()
    )
    return TestClient(app)


def _read(client) -> list[dict[str, Any]]:
    return client.get("/server/config").json()["values"][_SOURCES]


def _edited(client, **edit) -> list[dict[str, Any]]:
    """The sources as the app read them, with the first one edited."""
    sources = _read(client)
    first = sources[0]
    for part in ("location", "authentication"):
        first[part].update(edit.get(part, {}))
    return sources


def _body(sources) -> dict[str, Any]:
    return {"schema_version": "1", "changes": {_SOURCES: sources}}


_ELSEWHERE = [
    pytest.param({"location": {"host": "other.local"}}, id="host"),
    pytest.param({"location": {"port": 4450}}, id="port"),
    pytest.param({"authentication": {"username": "guest"}}, id="user"),
]
_PASSWORD = f"{_SOURCES}.nas.authentication.password"


def _issue_paths(answer) -> list[str]:
    return [issue["path"] for issue in answer.json()["issues"]]


def _dry_run(client, sources) -> list[str]:
    return _issue_paths(client.post("/server/config/validate", json=_body(sources)))


class TestASharePointedElsewhere:
    @pytest.mark.parametrize("edit", _ELSEWHERE)
    def test_the_dry_run_asks_for_the_password_again(self, client, edit):
        answer = client.post(
            "/server/config/validate", json=_body(_edited(client, **edit))
        )

        [issue] = answer.json()["issues"]
        assert (issue["path"], issue["severity"]) == (_PASSWORD, "error")
        assert "enter the password again" in issue["message"]

    @pytest.mark.parametrize("edit", _ELSEWHERE)
    def test_the_save_is_refused_the_same_way(self, client, library, edit):
        answer = client.put("/server/config", json=_body(_edited(client, **edit)))

        assert answer.status_code == 422
        assert _issue_paths(answer) == [_PASSWORD]
        assert library.music_sources[0].location.host == "nas.local"
        assert library.music_sources[0].authentication.password == SECRET

    @pytest.mark.parametrize("password", ["new", ""])
    def test_a_password_sent_with_it_is_what_was_asked_for(self, client, password):
        edit = {
            "location": {"host": "other.local"},
            "authentication": {"password": password},
        }
        sources = _edited(client, **edit)

        assert _dry_run(client, sources) == []
        assert client.put("/server/config", json=_body(sources)).status_code == 200


class TestAnEditThatKeepsTheScope:
    def test_nothing_is_reported_and_the_password_is_kept(self, client, library):
        sources = _edited(client, location={"path": "music/jazz"})

        assert _dry_run(client, sources) == []
        answer = client.put("/server/config", json=_body(sources))
        assert answer.status_code == 200
        assert _issue_paths(answer) == []
        assert library.music_sources[0].authentication.password == SECRET


class TestWhatASaveAnswers:
    def test_the_credentials_now_set(self, client):
        nas, _den, attic = _read(client)
        nas["authentication"]["password"] = ""

        answer = client.put("/server/config", json=_body([nas, attic]))

        assert answer.json()["secrets_set"] == [
            f"{_SOURCES}.attic.authentication.password"
        ]
        assert (
            answer.json()["secrets_set"]
            == client.get("/server/config").json()["secrets_set"]
        )

    def test_no_credential_is_in_it(self, client):
        answer = client.put("/server/config", json=_body(_read(client)))
        assert SECRET not in json.dumps(answer.json())


class _Applying:
    """Stands where the plugin lifecycle does: told, after a save, which
    plugin's settings changed and which paths within them."""

    def __init__(self):
        self.told: list[tuple[str, frozenset[str]]] = []

    async def __call__(self, name, changed):
        self.told.append((name, changed))

    def wait(self) -> list[tuple[str, frozenset[str]]]:
        # Applied after the save has answered, on the app's loop.
        for _ in range(200):
            if self.told:
                break
            time.sleep(0.01)
        return self.told


class TestASaveReachesThePlugin:
    def test_application_errors_never_include_the_exception_text(
        self, tmp_path, library, caplog
    ):
        apply = AsyncMock(side_effect=ValueError(SECRET))
        client = _client(tmp_path, library, settings_changed=apply)
        answer = client.put("/server/config", json=_body(_read(client)))
        assert answer.status_code == 200
        assert "localfiles could not apply its settings (ValueError)" in caplog.text
        assert SECRET not in caplog.text

    def test_with_the_paths_that_changed_within_it(self, tmp_path, library):
        applying = _Applying()
        client = _client(tmp_path, library, settings_changed=applying)

        answer = client.put("/server/config", json=_body(_read(client)))

        assert answer.status_code == 200
        [(name, changed)] = applying.wait()
        assert name == "localfiles"
        assert "music_sources" in changed
        assert not any(path.startswith("input_modules.") for path in changed)

    def test_not_when_the_save_is_refused(self, tmp_path, library):
        applying = _Applying()
        client = _client(tmp_path, library, settings_changed=applying)

        answer = client.put("/server/config", json=_body(_edited(client, location={"host": "other.local"})))

        assert answer.status_code == 422
        assert applying.told == []

    def test_before_the_module_listing_is_republished(self, tmp_path, library):
        applying = _Applying()
        client = _client(tmp_path, library, settings_changed=applying)
        observed = []

        async def republish():
            observed.append((library.enabled, list(applying.told)))

        client.app.state.republish_modules = republish
        answer = client.put("/server/config", json={
            "schema_version": "1", "changes": {"input_modules.localfiles.enabled": False},
        })

        assert answer.status_code == 200
        assert observed == [(False, [("localfiles", frozenset({"enabled"}))])]


    def test_not_when_a_field_read_once_at_startup_is_among_the_changes(
        self, tmp_path, library
    ):
        applying = _Applying()
        client = _client(
            tmp_path,
            library,
            settings_changed=applying,
            restart_paths=frozenset({_SOURCES}),
        )

        answer = client.put("/server/config", json=_body(_read(client)))

        assert answer.status_code == 200
        assert _read(client) == _body(_read(client))["changes"][_SOURCES]
        assert applying.told == []


class TestARenamedStreamer:
    def test_the_advertisement_and_the_receivers_follow(self, tmp_path, library):
        receiver = SimpleNamespace(server_name_changed=AsyncMock())
        client = _client(
            tmp_path, library, receiver,
            plugin_class=SimpleNamespace(RECEIVER=ReceiverDescriptor(title="Receiver", kind="test")),
        )
        discovery = SimpleNamespace(config_changed=AsyncMock())
        client.app.state.service_discovery = discovery

        answer = client.put("/server/config", json={
            "schema_version": "1", "changes": {"base_config.server.service_name": "Kitchen"},
        })

        assert answer.status_code == 200
        assert client.app.state.config.server.service_name == "Kitchen"
        discovery.config_changed.assert_awaited_once()
        receiver.server_name_changed.assert_awaited_once()

    def test_the_supervisor_reads_the_new_name_with_the_identity(
        self, tmp_path, library, monkeypatch
    ):
        monkeypatch.setattr("kalinka_server.config_route.get_server_id", lambda: "box-1")
        client = _client(tmp_path, library)
        client.app.state.service_discovery = SimpleNamespace(config_changed=AsyncMock())

        client.put("/server/config", json={
            "changes": {"base_config.server.service_name": "Kitchen"},
        })
        answer = client.get("/server/name")

        assert answer.json() == {"server_id": "box-1", "name": "Kitchen"}
        assert answer.headers["cache-control"] == "no-store"
        assert answer.headers["access-control-allow-origin"] == "*"

    def test_a_receiver_being_set_up_again_is_not_asked(self, tmp_path, library):
        receiver = SimpleNamespace(server_name_changed=AsyncMock())
        client = _client(
            tmp_path, library, receiver,
            plugin_class=SimpleNamespace(RECEIVER=ReceiverDescriptor(title="Receiver", kind="test")),
        )
        client.app.state.service_discovery = SimpleNamespace(config_changed=AsyncMock())
        client.app.state.modules.prepared_input_modules["localfiles"].mounted = False

        answer = client.put("/server/config", json={
            "schema_version": "1", "changes": {"base_config.server.service_name": "Kitchen"},
        })

        assert answer.status_code == 200
        receiver.server_name_changed.assert_not_awaited()

    def test_a_save_that_could_not_be_kept_is_not_applied(self, tmp_path, library, monkeypatch):
        from kalinka_server import config_route

        client = _client(tmp_path, library)
        previous = client.app.state.config.server.service_name
        discovery = SimpleNamespace(config_changed=AsyncMock())
        client.app.state.service_discovery = discovery

        def failed(*args):
            raise OSError("disk full")

        monkeypatch.setattr(config_route, "save_overrides", failed)
        answer = client.put("/server/config", json={
            "schema_version": "1", "changes": {"base_config.server.service_name": "Temporary"},
        })

        assert answer.status_code == 500
        assert client.app.state.config.server.service_name == previous
        assert "base_config.server.service_name" not in client.app.state.overrides
        discovery.config_changed.assert_not_awaited()


@pytest.mark.parametrize("failure", [OSError, ValueError])
def test_failed_save_keeps_restart_and_dependent_settings(
    tmp_path, library, monkeypatch, caplog, failure
):
    from kalinka_server import config_route
    from kalinka_server.config_overrides import load_overrides

    applying = _Applying()
    daily = "input_modules.localfiles.daily_rescan"
    client = _client(
        tmp_path, library, settings_changed=applying, restart_paths={_SOURCES, daily}
    )
    previous = library.model_copy(deep=True)
    overrides = client.app.state.overrides
    overrides[_SOURCES + ".old"] = "retained"
    changes = _body(_edited(client, authentication={"password": "replacement"}))
    changes["changes"][daily] = not library.daily_rescan

    def fail(*args):
        raise failure(SECRET)

    with monkeypatch.context() as patch:
        patch.setattr(config_route, "save_overrides", fail)
        response = client.put("/server/config", json=changes)

    assert response.status_code == 500
    assert "HTTP 500 during commit" in caplog.text
    assert SECRET not in caplog.text + response.text
    assert library == previous
    assert overrides == {_SOURCES + ".old": "retained"}
    assert applying.told == []
    name = "base_config.server.service_name"
    saved = client.put("/server/config", json={"changes": {name: "Room"}})
    assert saved.status_code == 200
    assert load_overrides(client.app.state.overrides_file) == {
        _SOURCES + ".old": "retained",
        name: "Room",
    }


def test_smb_password_survives_a_save_and_failed_restart_only_change(tmp_path, library):
    from kalinka_server.config_overrides import load_overrides
    from kalinka_server.device_secrets import key_path

    client = _client(tmp_path, library, restart_paths=frozenset({_SOURCES}))
    changes = _body(_edited(client, location={"path": "jazz"}))
    response = client.put("/server/config", json=changes)
    assert response.status_code == 200
    config = tmp_path / "overrides.json"
    persisted = config.read_bytes()
    assert SECRET.encode() not in persisted
    saved = load_overrides(str(config))
    assert saved[_SOURCES][0]["authentication"]["password"] == SECRET
    current = client.get("/server/config")
    assert SECRET not in current.text
    assert _PASSWORD in current.json()["secrets_set"]

    key_path(config).unlink()
    edited = _body(_edited(client, authentication={"password": "changed"}))
    response = client.put("/server/config", json=edited)
    assert response.status_code == 500
    assert library.music_sources[0].authentication.password == SECRET
    assert client.app.state.overrides == saved
    assert config.read_bytes() == persisted
