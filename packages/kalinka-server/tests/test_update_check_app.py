"""The release check's switch, through the production app."""

import asyncio

import httpx
import pytest

from kalinka_server import release_notes, server, update_check
from kalinka_server.config_model import KalinkaConfig
from tests.app_harness import isolate_app, running
from tests.release_check_clock import ReleaseCheckClock

RELEASE = "3.3.0"
_FEED = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
    f"<id>tag:github.com,2008:Repository/1/kalinka-v{RELEASE}</id>"
    "</entry></feed>"
)


@pytest.fixture
def github(monkeypatch, tmp_path):
    """The app's own release check, run by its own task, with GitHub answered
    here: the repositories whose releases feed was fetched."""
    isolate_app(monkeypatch, tmp_path)
    monkeypatch.setattr(update_check, "checker", update_check.UpdateChecker())
    monkeypatch.setattr(update_check, "_DPKG_STATUS", str(tmp_path / "dpkg-status"))
    monkeypatch.setattr(update_check, "get_version", lambda: "3.2.0")
    monkeypatch.setattr(update_check, "installed_renderer_version", lambda: "0.1.0")
    monkeypatch.setattr(update_check, "installed_supervisor_version", lambda: None)
    monkeypatch.setattr(update_check, "installed_web_version", lambda: None)
    asked = []

    async def fetch_feed(repo):
        asked.append(repo)
        return _FEED

    async def fetch_releases(repo):
        return []

    monkeypatch.setattr(update_check, "_fetch_feed", fetch_feed)
    monkeypatch.setattr(release_notes, "fetch_releases", fetch_releases)
    return asked


async def _app(tmp_path, *, check: bool):
    config = KalinkaConfig()
    config.server.update_check = check
    return await server.create_app(str(tmp_path / "overrides.json"), config, {})


async def _until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.01)


def _ticked() -> bool:
    return update_check.checker.installed_renderer == "0.1.0"


async def _switch(client, on: bool):
    schema_version = (await client.get("/server/config")).json()["schema_version"]
    return await client.put(
        "/server/config",
        json={"schema_version": schema_version, "changes": {update_check.SETTING: on}},
    )


async def test_switched_off_github_is_not_asked_and_nothing_is_offered(
    github, tmp_path
):
    async with running(await _app(tmp_path, check=False)) as client:
        await _until(_ticked)
        report = (await client.get("/server/update")).json()

    assert github == []
    assert report["update_check_enabled"] is False
    assert report["latest_version"] is None
    assert report["update_available"] is False
    assert report["packages"][0]["current_version"] == "0.1.0"
    assert not any(p["latest_version"] for p in report["packages"])


async def test_switching_it_on_looks_at_once(github, tmp_path):
    async with running(await _app(tmp_path, check=False)) as client:
        await _until(_ticked)
        saved = await _switch(client, True)
        await _until(lambda: update_check.checker.latest == RELEASE)
        report = (await client.get("/server/update")).json()

    assert saved.status_code == 200
    assert len(github) == 2
    assert report["update_check_enabled"] is True
    assert report["latest_version"] == RELEASE
    assert report["update_available"] is True


async def test_switching_it_off_stops_offering_the_update(github, tmp_path):
    async with running(await _app(tmp_path, check=True)) as client:
        await _until(lambda: update_check.checker.latest == RELEASE)
        saved = await _switch(client, False)
        await _until(lambda: update_check.checker.latest is None)
        report = (await client.get("/server/update")).json()

    assert saved.status_code == 200
    assert len(github) == 2
    assert report["update_check_enabled"] is False
    assert report["update_available"] is False


async def test_started_before_the_network_it_offers_the_release_a_minute_later(
    github, tmp_path, monkeypatch
):
    clock = ReleaseCheckClock(monkeypatch)
    answer = update_check._fetch_feed

    async def offline_until_the_first_wait(repo):
        if not clock.waits:
            raise httpx.ConnectError("offline")
        return await answer(repo)

    monkeypatch.setattr(update_check, "_fetch_feed", offline_until_the_first_wait)
    async with running(await _app(tmp_path, check=True)) as client:
        await clock.waiting(1)
        before = (await client.get("/server/update")).json()
        clock.lapse()
        await _until(lambda: update_check.checker.latest == RELEASE)
        after = (await client.get("/server/update")).json()

    assert clock.waits[0] == 60
    assert before["latest_version"] is None
    assert before["update_available"] is False
    assert after["latest_version"] == RELEASE
    assert after["update_available"] is True
