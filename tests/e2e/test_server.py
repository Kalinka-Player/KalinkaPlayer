"""The server comes up and says what it is."""

from __future__ import annotations


def test_the_server_reports_its_version_as_it_welcomes_renderers(kalinka, renderer):
    version = kalinka.get("/server/version")
    assert version["name"] == "kalinka-player"
    assert version["server_version"]
    assert version["server_version"] == renderer.welcome.server_version
    assert version["api_version"] == renderer.welcome.api_version
    assert renderer.server_id == kalinka.server_id


def test_with_the_release_check_off_the_server_asks_github_nothing(kalinka):
    update = kalinka.get("/server/update")
    assert update["update_check_enabled"] is False
    assert update["latest_version"] is None
    assert update["update_available"] is False
    assert "Release feed lookup failed" not in kalinka.log_since(0)
