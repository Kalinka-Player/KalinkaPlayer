"""An upgrade reaches further than the box it is pressed on."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import upgrade
from streamer import Streamer

_OWN = {"renderer_id": "1", "friendly_name": "Own", "kind": "native", "local": True, "status": "connected"}


class _Box:
    def log_cursor(self) -> str:
        return ""

    def run(self, command: str, **_) -> str:
        return "ActiveState=inactive\nInactiveExitTimestampMonotonic=0\n" if "systemctl show" in command else ""

    def wait_for_server(self, **_) -> str:
        return "5.27.0"


def _streamer(monkeypatch, *renderers: dict) -> Streamer:
    answers = {"/renderer/list": {"renderers": [_OWN, *renderers]},
               "/server/update": {"update_available": True, "latest_version": "5.28.0"}}
    monkeypatch.setattr(Streamer, "get", lambda self, path, **_: answers[path])
    return Streamer("http://box")


def test_only_native_renderers_elsewhere_are_visitors(monkeypatch):
    streamer = _streamer(monkeypatch, {**_OWN, "friendly_name": "Hi-fi", "local": False},
                         {**_OWN, "friendly_name": "A browser", "local": False, "kind": "browser"},
                         {**_OWN, "friendly_name": "Gone", "local": False, "status": "disconnected"})
    assert streamer.visiting_renderers() == ["Hi-fi"]


def test_no_upgrade_is_taken_while_someone_elses_renderer_is_connected(monkeypatch):
    streamer = _streamer(monkeypatch, {**_OWN, "friendly_name": "Hi-fi", "local": False})
    monkeypatch.setattr(Streamer, "raw", lambda *_, **__: SimpleNamespace(status_code=409))
    monkeypatch.setattr(Streamer, "put", lambda *_, **__: pytest.fail("the upgrade was asked for"))
    host = SimpleNamespace(publish=lambda: None, candidate=SimpleNamespace(release=lambda _: None))
    with pytest.raises(RuntimeError, match="Hi-fi would be upgraded as well"):
        upgrade.upgrade_through_kalinka(_Box(), streamer, host)


def test_a_renderer_that_connects_at_the_last_moment_is_noticed(monkeypatch):
    streamer = _streamer(monkeypatch)
    monkeypatch.setattr(Streamer, "put", lambda *_, **__: pytest.fail("the upgrade was asked for"))

    def refused_as_someone_connects(*_, **__):
        _streamer(monkeypatch, {**_OWN, "friendly_name": "Hi-fi", "local": False})
        return SimpleNamespace(status_code=409)

    monkeypatch.setattr(Streamer, "raw", refused_as_someone_connects)
    host = SimpleNamespace(publish=lambda: None, candidate=SimpleNamespace(release=lambda _: None))
    with pytest.raises(RuntimeError, match="Hi-fi would be upgraded as well"):
        upgrade.upgrade_through_kalinka(_Box(), streamer, host)
