"""The server comes up and says what it is."""

from __future__ import annotations


def test_the_server_reports_its_version_as_it_welcomes_renderers(kalinka, renderer):
    version = kalinka.get("/server/version")
    assert version["name"] == "kalinka-player"
    assert version["server_version"]
    assert version["server_version"] == renderer.welcome.server_version
    assert version["api_version"] == renderer.welcome.api_version
    assert renderer.server_id == kalinka.server_id
