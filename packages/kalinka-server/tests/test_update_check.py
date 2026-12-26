"""Tests for the update-check module behind GET /server/update."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import pytest

from kalinka_server import update_check
from kalinka_server.update_check import (
    _BUNDLE_TAG_PREFIX,
    _RENDERER_TAG_PREFIX,
    UpdateChecker,
    deb_is_newer,
    installed_renderer_version,
    is_newer,
    latest_release_version,
    upgrade_supported,
    validate_upgrade_request,
)
from tests.release_check_clock import ReleaseCheckClock


def _feed(*tags):
    """Minimal GitHub releases.atom document with the given tags, newest first."""
    entries = "".join(
        f"<entry><id>tag:github.com,2008:Repository/12345/{tag}</id>"
        f"<title>{tag}</title></entry>"
        for tag in tags
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        f"<title>Release notes</title>{entries}</feed>"
    )


_FETCH_WEB = UpdateChecker._fetch_web


@pytest.fixture(autouse=True)
def _no_browser_player(monkeypatch):
    """No app releases and no browser player here, unless a test says so."""

    async def no_feed(self):
        return None

    monkeypatch.setattr(UpdateChecker, "_fetch_web", no_feed)
    monkeypatch.setattr(update_check, "installed_web_version", lambda: None)


class _FakeRun:
    """Stands in for subprocess.run, recording the command it was given."""

    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout
        self.commands = []

    def __call__(self, cmd, **kwargs):
        self.commands.append(cmd)
        return self


class TestRepo:
    """The old owner's names only redirect, so the hourly check would follow a
    repository created again under either of them."""

    def test_defaults_to_the_project_organisation(self, monkeypatch):
        monkeypatch.delenv("KALINKA_REPO", raising=False)
        assert update_check._repo() == "Kalinka-Player/KalinkaPlayer"

    def test_the_app_defaults_to_the_project_organisation(self, monkeypatch):
        monkeypatch.delenv("KALINKA_WEB_REPO", raising=False)
        assert update_check._web_repo() == "Kalinka-Player/KalinkaAI"


class TestLatestReleaseVersion:
    def test_picks_first_matching_release(self):
        feed = _feed("kalinka-v3.3.0", "kalinka-v3.2.0")
        assert latest_release_version(feed, _BUNDLE_TAG_PREFIX) == "3.3.0"

    def test_skips_foreign_tags(self):
        feed = _feed("jamendo-ai-v2", "kalinka-v3.3.0")
        assert latest_release_version(feed, _BUNDLE_TAG_PREFIX) == "3.3.0"

    def test_renderer_and_bundle_trains_do_not_shadow_each_other(self):
        feed = _feed("kalinka-renderer-v0.2.0", "kalinka-v3.3.0")
        assert latest_release_version(feed, _BUNDLE_TAG_PREFIX) == "3.3.0"
        assert latest_release_version(feed, _RENDERER_TAG_PREFIX) == "0.2.0"

    def test_none_when_no_matching_release(self):
        foreign = _feed("jamendo-ai-v1")
        assert latest_release_version(foreign, _BUNDLE_TAG_PREFIX) is None
        assert latest_release_version(_feed(), _BUNDLE_TAG_PREFIX) is None

    def test_none_on_malformed_feed(self):
        assert latest_release_version("<html>not a feed", _BUNDLE_TAG_PREFIX) is None


class TestIsNewer:
    def test_newer(self):
        assert is_newer("3.3.0", "3.2.0")

    def test_equal_and_older(self):
        assert not is_newer("3.2.0", "3.2.0")
        assert not is_newer("3.1.0", "3.2.0")

    def test_release_beats_dev_build_of_same_version(self):
        assert is_newer("3.3.0", "3.3.0.dev5+g1234567")

    def test_unbuilt_source_tree_reads_as_older(self):
        assert is_newer("3.2.0", "0.0.0")

    def test_invalid_versions_are_not_newer(self):
        assert not is_newer("not-a-version", "3.2.0")
        assert not is_newer("3.3.0", "not-a-version")


class TestInstalledRendererVersion:
    def test_reports_the_installed_package_version(self, monkeypatch):
        run = _FakeRun(stdout="installed 0.2.0\n")
        monkeypatch.setattr(update_check.subprocess, "run", run)
        assert installed_renderer_version() == "0.2.0"
        assert run.commands[0][:2] == ["dpkg-query", "-W"]

    def test_none_when_the_package_is_not_installed(self, monkeypatch):
        monkeypatch.setattr(
            update_check.subprocess, "run", _FakeRun(returncode=1)
        )
        assert installed_renderer_version() is None

    def test_none_when_a_known_package_has_no_version(self, monkeypatch):
        # dpkg-query succeeds with an empty Version for a purged package.
        monkeypatch.setattr(update_check.subprocess, "run", _FakeRun(stdout=""))
        assert installed_renderer_version() is None

    def test_removed_package_is_not_installed(self, monkeypatch):
        monkeypatch.setattr(update_check.subprocess, "run", _FakeRun(stdout="config-files 0.2.0"))
        assert installed_renderer_version() is None

    def test_none_without_dpkg(self, monkeypatch):
        def missing(*args, **kwargs):
            raise FileNotFoundError("dpkg-query")

        monkeypatch.setattr(update_check.subprocess, "run", missing)
        assert installed_renderer_version() is None


class TestDebIsNewer:
    def test_asks_dpkg_and_reads_its_verdict(self, monkeypatch):
        run = _FakeRun(returncode=0)
        monkeypatch.setattr(update_check.subprocess, "run", run)
        assert deb_is_newer("0.2.0", "0.1.0")
        assert run.commands[0] == [
            "dpkg",
            "--compare-versions",
            "0.2.0",
            "gt",
            "0.1.0",
        ]

    def test_not_newer_when_dpkg_says_no(self, monkeypatch):
        monkeypatch.setattr(
            update_check.subprocess, "run", _FakeRun(returncode=1)
        )
        assert not deb_is_newer("0.1.0", "0.2.0")

    def test_not_newer_when_dpkg_cannot_be_run(self, monkeypatch):
        def missing(*args, **kwargs):
            raise FileNotFoundError("dpkg")

        monkeypatch.setattr(update_check.subprocess, "run", missing)
        assert not deb_is_newer("0.2.0", "0.1.0")


class TestUpgradeSupported:
    def test_supported_when_root_side_files_exist(self, tmp_path, monkeypatch):
        script = tmp_path / "install-release.sh"
        unit = tmp_path / "kalinka-upgrade.path"
        script.touch()
        unit.touch()
        monkeypatch.delenv("KALINKA_PREFIX", raising=False)
        monkeypatch.setattr(update_check, "_UPGRADE_SCRIPT", str(script))
        monkeypatch.setattr(update_check, "_UPGRADE_PATH_UNIT", str(unit))
        assert upgrade_supported()

    def test_unsupported_when_files_missing(self, tmp_path, monkeypatch):
        monkeypatch.delenv("KALINKA_PREFIX", raising=False)
        monkeypatch.setattr(
            update_check, "_UPGRADE_SCRIPT", str(tmp_path / "missing.sh")
        )
        monkeypatch.setattr(
            update_check, "_UPGRADE_PATH_UNIT", str(tmp_path / "missing.path")
        )
        assert not upgrade_supported()

    def test_unsupported_under_dev_prefix(self, tmp_path, monkeypatch):
        """A dev fakeroot has no systemd watching its run dir, so upgrade
        must read as unsupported even if a deb install exists on the box."""
        script = tmp_path / "install-release.sh"
        unit = tmp_path / "kalinka-upgrade.path"
        script.touch()
        unit.touch()
        monkeypatch.setenv("KALINKA_PREFIX", str(tmp_path))
        monkeypatch.setattr(update_check, "_UPGRADE_SCRIPT", str(script))
        monkeypatch.setattr(update_check, "_UPGRADE_PATH_UNIT", str(unit))
        assert not upgrade_supported()


class TestValidateUpgradeRequest:
    def test_accepts_matching_available_update(self):
        assert validate_upgrade_request("3.3.0", "3.3.0", "3.2.0") is None

    def test_rejects_when_no_update_known(self):
        assert validate_upgrade_request("3.3.0", None, "3.2.0") is not None

    def test_rejects_after_upgrade_already_happened(self):
        # Server upgraded to 3.3.0; a retried request for 3.3.0 must not
        # fire the installer again.
        assert validate_upgrade_request("3.3.0", "3.3.0", "3.3.0") is not None

    def test_rejects_stale_target_version(self):
        # A newer release was published since the client saw the banner.
        assert validate_upgrade_request("3.3.0", "3.4.0", "3.2.0") is not None

    def test_accepts_current_bundle_when_only_the_renderer_is_behind(self):
        # One installer run covers both, so the client keeps echoing the
        # bundle version it was shown.
        assert (
            validate_upgrade_request("3.3.0", "3.3.0", "3.3.0", True) is None
        )

    def test_rejects_stale_target_even_with_a_behind_renderer(self):
        assert (
            validate_upgrade_request("3.2.0", "3.3.0", "3.3.0", True)
            is not None
        )


class TestMaybeAutoUpgrade:
    def _armed_checker(self, monkeypatch, latest="3.3.0", supported=True):
        """Checker with an available update; records request_upgrade calls."""
        checker = UpdateChecker()
        checker._latest = latest
        requests = []
        monkeypatch.setattr(
            update_check, "request_upgrade", lambda: requests.append(1)
        )
        monkeypatch.setattr(
            update_check, "upgrade_supported", lambda: supported
        )
        monkeypatch.setattr(update_check, "get_version", lambda: "3.2.0")
        return checker, requests

    def _attempt(self, checker, at, stopped=None, renderers_ready=None):
        async def probe():
            return stopped

        asyncio.run(
            checker.maybe_auto_upgrade(
                None if stopped is None else probe,
                renderers_ready,
                now=at,
            )
        )

    def test_fires_in_quiet_hours(self, monkeypatch):
        checker, requests = self._armed_checker(monkeypatch)
        self._attempt(checker, datetime(2026, 7, 27, 3, 30))
        assert requests == [1]

    def test_does_not_fire_outside_quiet_hours(self, monkeypatch):
        checker, requests = self._armed_checker(monkeypatch)
        self._attempt(checker, datetime(2026, 7, 27, 14, 0))
        self._attempt(checker, datetime(2026, 7, 27, 6, 0))
        assert requests == []

    def test_at_most_one_attempt_per_day(self, monkeypatch):
        checker, requests = self._armed_checker(monkeypatch)
        self._attempt(checker, datetime(2026, 7, 27, 3, 0))
        self._attempt(checker, datetime(2026, 7, 27, 4, 0))
        assert requests == [1]
        # A failed install leaves the server running; retry next night.
        self._attempt(checker, datetime(2026, 7, 28, 3, 0))
        assert requests == [1, 1]

    def test_does_not_fire_without_newer_release(self, monkeypatch):
        checker, requests = self._armed_checker(monkeypatch, latest=None)
        self._attempt(checker, datetime(2026, 7, 27, 3, 0))
        checker._latest = "3.2.0"  # equal to running version
        self._attempt(checker, datetime(2026, 7, 27, 4, 0))
        assert requests == []

    def test_fires_for_a_behind_renderer_alone(self, monkeypatch):
        # Bundle equal to the running version; only the renderer is behind.
        checker, requests = self._armed_checker(monkeypatch, latest="3.2.0")
        checker._renderer.behind = True
        self._attempt(checker, datetime(2026, 7, 27, 3, 0))
        assert requests == [1]

    def test_does_not_fire_when_unsupported(self, monkeypatch):
        checker, requests = self._armed_checker(monkeypatch, supported=False)
        self._attempt(checker, datetime(2026, 7, 27, 3, 0))
        assert requests == []

    def test_postponed_while_playing_then_fires_when_stopped(
        self, monkeypatch
    ):
        checker, requests = self._armed_checker(monkeypatch)
        self._attempt(checker, datetime(2026, 7, 27, 3, 0), stopped=False)
        assert requests == []
        # Playback stopping later in the same window still upgrades tonight.
        self._attempt(checker, datetime(2026, 7, 27, 4, 0), stopped=True)
        assert requests == [1]


    def test_renderers_are_brought_forward_before_the_server_moves(
        self, monkeypatch
    ):
        """A release can move the renderer protocol, and a renderer stranded on
        another machine is the expensive failure — so it goes first."""
        checker, requests = self._armed_checker(monkeypatch)
        calls = []

        async def not_yet():
            calls.append(1)
            return False

        self._attempt(
            checker, datetime(2026, 7, 27, 3, 30), renderers_ready=not_yet
        )
        assert calls == [1]
        assert requests == []

        # The tick after the renderers came back finds nothing left to do.
        async def ready():
            return True

        self._attempt(
            checker, datetime(2026, 7, 27, 4, 30), renderers_ready=ready
        )
        assert requests == [1]

    def test_a_failing_renderer_check_holds_the_server_where_it_is(
        self, monkeypatch
    ):
        checker, requests = self._armed_checker(monkeypatch)

        async def boom():
            raise RuntimeError("registry is having a moment")

        self._attempt(checker, datetime(2026, 7, 27, 3, 30), renderers_ready=boom)
        assert requests == []

    def test_switched_off_while_the_renderers_go_first_the_server_stays(
        self, monkeypatch
    ):
        checker, requests = self._armed_checker(monkeypatch)
        checker._enabled = lambda: False

        async def switched_off_meanwhile():
            checker.wake()
            return True

        self._attempt(
            checker,
            datetime(2026, 7, 27, 3, 30),
            renderers_ready=switched_off_meanwhile,
        )
        assert requests == []

    @pytest.fixture
    def zone_at(self, monkeypatch):
        """Moves the process's zone so that the local hour is the one given."""

        def move(hour):
            offset = (hour - datetime.now(timezone.utc).hour + 12) % 24 - 12
            zone.setenv("TZ", f"LOCAL{-offset:+d}")

        with monkeypatch.context() as zone:
            yield move
        time.tzset()

    def test_a_zone_changed_while_running_moves_the_quiet_hours(
        self, monkeypatch, zone_at
    ):
        checker, requests = self._armed_checker(monkeypatch)
        zone_at(16)
        self._attempt(checker, None)
        assert requests == []

        zone_at(4)
        self._attempt(checker, None)
        assert requests == [1]


class TestUpdateChecker:
    def _checker_with_fetches(self, results, monkeypatch, installed=None):
        checker = UpdateChecker()
        fetches = iter(results)

        async def fake_fetch():
            return next(fetches)

        checker._fetch = fake_fetch
        monkeypatch.setattr(
            update_check, "installed_renderer_version", lambda: installed
        )
        monkeypatch.setattr(update_check, "deb_is_newer", lambda a, b: True)
        return checker

    def test_starts_with_no_known_release(self):
        checker = UpdateChecker()
        assert checker.latest is None
        assert checker.latest_renderer is None
        assert checker.installed_renderer is None

    def test_check_updates_both_release_trains(self, monkeypatch):
        checker = self._checker_with_fetches(
            [_feed("kalinka-v3.3.0", "kalinka-renderer-v0.2.0")],
            monkeypatch,
            installed="0.1.0",
        )
        asyncio.run(checker.check_now())
        assert checker.latest == "3.3.0"
        assert checker.latest_renderer == "0.2.0"
        assert checker.installed_renderer == "0.1.0"

    def test_failed_check_keeps_last_known_result(self, monkeypatch):
        # An available update must not vanish on a network blip.
        checker = self._checker_with_fetches(
            [_feed("kalinka-v3.3.0", "kalinka-renderer-v0.2.0"), None],
            monkeypatch,
        )

        async def fetch_web():
            return _feed("v0.21.2")

        checker._fetch_web = fetch_web

        async def run():
            assert await checker.check_now()
            assert not await checker.check_now()

        asyncio.run(run())
        assert checker.latest == "3.3.0"
        assert checker.latest_renderer == "0.2.0"

    def test_a_feed_page_without_a_renderer_release_keeps_the_known_one(
        self, monkeypatch
    ):
        # Renderer releases are rare enough to fall off the single feed page.
        checker = self._checker_with_fetches(
            [
                _feed("kalinka-v3.3.0", "kalinka-renderer-v0.2.0"),
                _feed("kalinka-v3.4.0"),
            ],
            monkeypatch,
        )

        async def run():
            await checker.check_now()
            await checker.check_now()

        asyncio.run(run())
        assert checker.latest == "3.4.0"
        assert checker.latest_renderer == "0.2.0"


class TestRendererUpdateAvailable:
    def _checked(self, monkeypatch, installed, published, newer=True):
        """Checker after one check against the given local/published pair."""
        checker = UpdateChecker()

        async def fake_fetch():
            tags = ["kalinka-v3.3.0"]
            if published:
                tags.append(f"kalinka-renderer-v{published}")
            return _feed(*tags)

        checker._fetch = fake_fetch
        monkeypatch.setattr(
            update_check, "installed_renderer_version", lambda: installed
        )
        monkeypatch.setattr(update_check, "deb_is_newer", lambda a, b: newer)
        asyncio.run(checker.check_now())
        return checker

    def test_available_when_the_release_outranks_the_installed_package(
        self, monkeypatch
    ):
        checker = self._checked(monkeypatch, "0.1.0", "0.2.0")
        assert checker.renderer_update_available()

    def test_not_available_when_up_to_date(self, monkeypatch):
        checker = self._checked(monkeypatch, "0.2.0", "0.2.0", newer=False)
        assert not checker.renderer_update_available()

    def test_not_available_when_no_renderer_is_installed(self, monkeypatch):
        # Adding one is an install decision, not an upgrade.
        checker = self._checked(monkeypatch, None, "0.2.0")
        assert not checker.renderer_update_available()

    def test_not_available_when_no_renderer_release_is_known(self, monkeypatch):
        checker = self._checked(monkeypatch, "0.1.0", None)
        assert not checker.renderer_update_available()

    def test_not_available_before_the_first_check(self):
        assert not UpdateChecker().renderer_update_available()

    def test_update_available_covers_either_component(self, monkeypatch):
        checker = self._checked(monkeypatch, "0.1.0", "0.2.0")
        monkeypatch.setattr(update_check, "get_version", lambda: "3.3.0")
        assert not checker.bundle_update_available()
        assert checker.update_available()

class TestSupervisorUpdates:
    @pytest.mark.parametrize("package", ["renderer", "supervisor"])
    async def test_package_update_waits_for_a_bundle_target(self, monkeypatch, package):
        checker = UpdateChecker()
        monkeypatch.setattr(update_check, "get_version", lambda: "5.7.0")
        monkeypatch.setattr(update_check, "installed_renderer_version", lambda: "0.1.0")
        monkeypatch.setattr(update_check, "installed_supervisor_version", lambda: "0.1.0")
        feeds = iter([
            _feed(f"kalinka-{package}-v0.2.0"),
            _feed("kalinka-v5.7.0"),
            _feed(f"kalinka-{package}-v0.2.0"),
        ])

        async def fetch():
            return next(feeds)

        monkeypatch.setattr(checker, "_fetch", fetch)
        await checker.check_now()
        assert checker.latest is None
        assert getattr(checker, f"latest_{package}") == "0.2.0"
        assert not checker.update_available()
        assert not checker.renderer_update_available()
        assert not checker.supervisor_update_available()

        for _ in range(2):
            await checker.check_now()
            assert checker.update_available()
            assert validate_upgrade_request(
                checker.latest, checker.latest, "5.7.0",
                checker.package_update_available(),
            ) is None

    async def test_supervisor_only_update_is_offered(self, monkeypatch):
        checker = UpdateChecker()
        monkeypatch.setattr(update_check, 'get_version', lambda: '5.7.0')
        monkeypatch.setattr(update_check, 'installed_renderer_version', lambda: None)
        monkeypatch.setattr(update_check, 'installed_supervisor_version', lambda: '0.1.0')
        async def fetch():
            return _feed('kalinka-supervisor-v0.2.0', 'kalinka-v5.7.0')
        monkeypatch.setattr(checker, '_fetch', fetch)
        await checker.check_now()
        assert checker.update_available()
        assert checker.supervisor_update_available()
        assert checker.latest_supervisor == '0.2.0'
        assert checker.installed_supervisor == '0.1.0'
        assert validate_upgrade_request('5.7.0', checker.latest, '5.7.0', package_behind=True) is None
        assert validate_upgrade_request('5.6.0', checker.latest, '5.7.0', package_behind=True) is not None

    async def test_absent_supervisor_is_not_an_update(self, monkeypatch):
        checker = UpdateChecker()
        monkeypatch.setattr(update_check, 'installed_renderer_version', lambda: None)
        monkeypatch.setattr(update_check, 'installed_supervisor_version', lambda: None)
        async def fetch():
            return _feed('kalinka-supervisor-v0.2.0')
        monkeypatch.setattr(checker, '_fetch', fetch)
        await checker.check_now()
        assert not checker.supervisor_update_available()

    async def test_supervisor_release_survives_feed_rotation(self, monkeypatch):
        checker = UpdateChecker()
        monkeypatch.setattr(update_check, 'installed_renderer_version', lambda: None)
        monkeypatch.setattr(update_check, 'installed_supervisor_version', lambda: '0.1.0~ci.4')
        feeds = iter([_feed('kalinka-supervisor-v0.1.0'), _feed('kalinka-v5.7.0')])
        async def fetch():
            return next(feeds)
        monkeypatch.setattr(checker, '_fetch', fetch)
        await checker.check_now()
        await checker.check_now()
        assert checker.supervisor_update_available()


class TestRefreshInstalled:
    """A package the installer moves without restarting Core."""

    @pytest.fixture
    def box(self, monkeypatch, tmp_path):
        status = tmp_path / "status"
        status.touch()
        os.utime(status, ns=(1, 1))
        monkeypatch.setattr(update_check, "_DPKG_STATUS", str(status))
        monkeypatch.setattr(update_check, "deb_is_newer", lambda new, old: new != old)
        installed = {
            package: "0.1.0"
            for package in ("renderer", "transcoder", "supervisor", "web")
        }
        reads = []

        def reader(package):
            def read():
                reads.append(package)
                return installed[package]

            return read

        for package in installed:
            monkeypatch.setattr(
                update_check, f"installed_{package}_version", reader(package)
            )
        feeds = [
            _feed(
                "kalinka-v5.7.0",
                "kalinka-renderer-v0.2.0",
                "kalinka-transcoder-v0.2.0",
                "kalinka-supervisor-v0.2.0",
            )
        ]
        web_feeds = [_feed("v0.2.0")]
        checker = UpdateChecker()

        async def fetch():
            return feeds.pop(0) if feeds else None

        async def fetch_web():
            return web_feeds.pop(0) if web_feeds else None

        checker._fetch = fetch
        checker._fetch_web = fetch_web
        asyncio.run(checker.check_now())

        def install(package, version, stamp):
            installed[package] = version
            os.utime(status, ns=(stamp, stamp))

        return checker, install, reads

    @pytest.mark.parametrize(
        "package", ["renderer", "transcoder", "supervisor", "web"]
    )
    def test_an_installed_upgrade_stops_being_offered(self, box, package):
        checker, install, _ = box
        listed = lambda: next(
            p for p in checker.packages() if p["name"] == f"kalinka-{package}"
        )
        assert listed()["update_available"]

        install(package, "0.2.0", 2)
        checker.refresh_installed()

        assert listed()["current_version"] == "0.2.0"
        assert not listed()["update_available"]

    def test_every_package_is_listed_with_what_a_client_shows(self, box, monkeypatch):
        monkeypatch.delenv("KALINKA_REPO", raising=False)
        monkeypatch.delenv("KALINKA_WEB_REPO", raising=False)
        checker, _, _ = box
        player = "https://github.com/Kalinka-Player/KalinkaPlayer/releases/tag/"
        app = "https://github.com/Kalinka-Player/KalinkaAI/releases/tag/"
        assert [
            (p["name"], p["label"], p["release_url"]) for p in checker.packages()
        ] == [
            ("kalinka-renderer", "Renderer", player + "kalinka-renderer-v0.2.0"),
            ("kalinka-transcoder", "Transcoder", player + "kalinka-transcoder-v0.2.0"),
            ("kalinka-supervisor", "Supervisor", player + "kalinka-supervisor-v0.2.0"),
            ("kalinka-web", "Web player", app + "v0.2.0"),
        ]
        assert checker.packages()[1] | {"release_url": None} == {
            "name": "kalinka-transcoder",
            "label": "Transcoder",
            "current_version": "0.1.0",
            "latest_version": "0.2.0",
            "update_available": True,
            "release_url": None,
        }

    def test_packages_are_not_read_again_while_dpkg_is_unchanged(self, box):
        checker, _, reads = box
        read_by_check = len(reads)

        checker.refresh_installed()
        checker.refresh_installed()

        assert len(reads) == read_by_check

    def test_a_check_without_the_feed_still_settles_what_is_installed(self, box):
        checker, install, _ = box
        install("supervisor", "0.2.0", 2)

        assert not asyncio.run(checker.check_now())

        assert checker.latest_supervisor == "0.2.0"
        assert not checker.supervisor_update_available()
        assert checker.renderer_update_available()


class TestBrowserPlayerUpdates:
    """The browser player comes from the app's releases, not the bundle's."""

    def _checker(self, monkeypatch, installed, bundle_feeds, web_feeds):
        monkeypatch.setattr(update_check, "get_version", lambda: "5.7.0")
        monkeypatch.setattr(update_check, "installed_renderer_version", lambda: None)
        monkeypatch.setattr(update_check, "installed_supervisor_version", lambda: None)
        monkeypatch.setattr(update_check, "installed_web_version", lambda: installed)
        monkeypatch.setattr(update_check, "deb_is_newer", lambda new, old: new != old)
        checker = UpdateChecker()

        async def fetch():
            return bundle_feeds.pop(0)

        async def fetch_web():
            return web_feeds.pop(0)

        checker._fetch = fetch
        checker._fetch_web = fetch_web
        return checker

    def test_a_newer_app_release_is_offered_without_a_server_release(
        self, monkeypatch
    ):
        checker = self._checker(
            monkeypatch, "0.21.1", [_feed("kalinka-v5.7.0")], [_feed("v0.21.2")]
        )
        assert asyncio.run(checker.check_now())

        assert checker.latest == "5.7.0"
        assert checker.latest_web == "0.21.2"
        assert checker.installed_web == "0.21.1"
        assert not checker.bundle_update_available()
        assert checker.web_update_available()
        assert checker.update_available()
        assert validate_upgrade_request(
            "5.7.0", checker.latest, "5.7.0", checker.package_update_available()
        ) is None

    def test_a_box_without_the_browser_player_is_not_offered_one(
        self, monkeypatch
    ):
        checker = self._checker(
            monkeypatch, None, [_feed("kalinka-v5.7.0")], [_feed("v0.21.2")]
        )
        asyncio.run(checker.check_now())

        assert not checker.web_update_available()
        assert not checker.update_available()

    def test_an_unreachable_app_feed_keeps_the_known_release(self, monkeypatch):
        checker = self._checker(
            monkeypatch,
            "0.21.1",
            [_feed("kalinka-v5.7.0"), _feed("kalinka-v5.7.0")],
            [_feed("v0.21.2"), None],
        )

        async def run():
            await checker.check_now()
            return await checker.check_now()

        assert not asyncio.run(run())
        assert checker.latest_web == "0.21.2"
        assert checker.web_update_available()

    def test_waits_for_a_bundle_target_to_echo(self, monkeypatch):
        checker = self._checker(monkeypatch, "0.21.1", [None], [_feed("v0.21.2")])
        assert not asyncio.run(checker.check_now())

        assert checker.latest is None
        assert checker.latest_web == "0.21.2"
        assert not checker.web_update_available()

    def test_a_fetched_feed_without_a_server_release_is_still_an_answer(
        self, monkeypatch
    ):
        # Four trains share the feed's ten entries, so the bundle can fall off.
        checker = self._checker(
            monkeypatch,
            "0.21.1",
            [_feed("kalinka-renderer-v0.2.0")],
            [_feed("v0.21.2")],
        )
        assert asyncio.run(checker.check_now())

        assert checker.latest is None


@asynccontextmanager
async def _ticking(checker, **switches):
    task = asyncio.create_task(checker.run(**switches))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _until(condition):
    async with asyncio.timeout(1):
        while not condition():
            await asyncio.sleep(0.01)


class TestTheSwitch:
    """``server.update_check`` off: nothing is asked of GitHub, so nothing is
    offered, and turned on it looks at once rather than at the hour."""

    @pytest.fixture
    def github(self, monkeypatch):
        """The repositories whose releases feed was fetched; every train has a
        release newer than what runs here."""
        asked = []

        async def fetch_feed(repo):
            asked.append(repo)
            return _feed("kalinka-v3.3.0", "kalinka-renderer-v0.2.0", "v0.21.2")

        monkeypatch.setattr(update_check, "_fetch_feed", fetch_feed)
        monkeypatch.setattr(UpdateChecker, "_fetch_web", _FETCH_WEB)
        monkeypatch.setattr(update_check, "get_version", lambda: "3.2.0")
        monkeypatch.setattr(update_check, "installed_renderer_version", lambda: "0.1.0")
        monkeypatch.setattr(update_check, "installed_supervisor_version", lambda: None)
        monkeypatch.setattr(update_check, "deb_is_newer", lambda new, old: new != old)
        return asked

    @staticmethod
    def _ticked(checker):
        return checker.installed_renderer == "0.1.0"

    async def test_off_from_the_start_it_asks_github_nothing(self, github):
        checker = UpdateChecker()
        async with _ticking(checker, enabled=lambda: False):
            await _until(lambda: self._ticked(checker))

        assert github == []
        assert checker.latest is None
        assert not checker.update_available()

    async def test_off_it_never_upgrades_by_itself(self, github, monkeypatch):
        attempts = []

        async def attempt(*_args):
            attempts.append(True)

        checker = UpdateChecker()
        monkeypatch.setattr(checker, "maybe_auto_upgrade", attempt)
        async with _ticking(
            checker, enabled=lambda: False, auto_upgrade_enabled=lambda: True
        ):
            await _until(lambda: self._ticked(checker))

        assert attempts == []

    async def test_turned_on_it_looks_at_once(self, github):
        switch = [False]
        checker = UpdateChecker()
        async with _ticking(checker, enabled=lambda: switch[0]):
            await _until(lambda: self._ticked(checker))
            switch[0] = True
            checker.wake()
            await _until(lambda: checker.latest == "3.3.0")
            await asyncio.sleep(0.05)

        assert sorted(github) == sorted(
            [update_check._repo(), update_check._web_repo()]
        )
        assert checker.latest_web == "0.21.2"
        assert checker.update_available()

    async def test_turned_off_it_forgets_what_it_had_found(self, github):
        switch = [True]
        checker = UpdateChecker()
        async with _ticking(checker, enabled=lambda: switch[0]):
            await _until(lambda: checker.latest == "3.3.0")
            assert checker.renderer_update_available()
            switch[0] = False
            checker.wake()
            await _until(lambda: checker.latest is None)

        assert len(github) == 2
        assert checker.latest_renderer is None
        assert checker.latest_supervisor is None
        assert checker.latest_web is None
        assert checker.installed_renderer == "0.1.0"
        assert not checker.update_available()
        assert not checker.renderer_update_available()
        assert validate_upgrade_request(
            "3.3.0", checker.latest, "3.2.0", checker.package_update_available()
        ) == "No update available"

    async def test_turned_off_it_offers_nothing_from_that_moment(self, github):
        switch = [True]
        checker = UpdateChecker()
        async with _ticking(checker, enabled=lambda: switch[0]):
            await _until(lambda: checker.latest == "3.3.0")
            switch[0] = False
            checker.wake()
            assert checker.latest is None
            assert not checker.update_available()

    async def test_turned_off_while_the_feed_is_read_it_keeps_nothing(
        self, github, monkeypatch
    ):
        switch = [True]
        checker = UpdateChecker()
        attempts = []
        reads = []

        async def fetch_feed(repo):
            switch[0] = False
            checker.wake()
            return _feed("kalinka-v3.3.0")

        async def attempt(*_args):
            attempts.append(True)

        def read_supervisor():
            reads.append(True)
            return None

        monkeypatch.setattr(update_check, "_fetch_feed", fetch_feed)
        monkeypatch.setattr(
            update_check, "installed_supervisor_version", read_supervisor
        )
        monkeypatch.setattr(checker, "maybe_auto_upgrade", attempt)
        async with _ticking(
            checker, enabled=lambda: switch[0], auto_upgrade_enabled=lambda: True
        ):
            await _until(lambda: len(reads) >= 2)

        assert checker.latest is None
        assert attempts == []


class _GitHub:
    """Both releases feeds; a repository in ``down`` does not answer."""

    def __init__(self):
        self.bundle = update_check._repo()
        self.web = update_check._web_repo()
        self.down = {self.bundle, self.web}
        self.feed = _feed("kalinka-v3.3.0", "v0.21.2")
        self.asked = []

    @property
    def checks(self):
        return self.asked.count(self.bundle)

    async def fetch_feed(self, repo):
        self.asked.append(repo)
        if repo in self.down:
            raise httpx.ConnectError(f"{repo} unreachable")
        return self.feed


def _ladder_reasons(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("A releases feed could not be fetched")
    ]


class TestTheRetryLadder:
    """A check that cannot fetch a releases feed, as on a box that starts
    before its network is up, is tried again 1, 3 and 8 minutes later and
    then every 5 minutes until both feeds answer; then the hour resumes."""

    @pytest.fixture
    def github(self, monkeypatch):
        github = _GitHub()
        monkeypatch.setattr(update_check, "_fetch_feed", github.fetch_feed)
        monkeypatch.setattr(UpdateChecker, "_fetch_web", _FETCH_WEB)
        monkeypatch.setattr(update_check, "installed_renderer_version", lambda: None)
        monkeypatch.setattr(update_check, "installed_supervisor_version", lambda: None)
        return github

    @pytest.fixture
    def clock(self, monkeypatch):
        return ReleaseCheckClock(monkeypatch)

    async def test_a_failed_first_check_is_tried_again_a_minute_later(
        self, github, clock
    ):
        checker = UpdateChecker()
        async with _ticking(checker):
            await clock.waiting(1)
            assert checker.latest is None
            github.down = set()
            clock.lapse()
            await clock.waiting(2)

        assert github.checks == 2
        assert clock.waits == [60, 3600]
        assert checker.latest == "3.3.0"

    async def test_it_keeps_trying_every_five_minutes_and_says_why_once(
        self, github, clock, caplog
    ):
        caplog.set_level("INFO", logger=update_check.__name__)
        checker = UpdateChecker()
        async with _ticking(checker):
            for count in range(1, 6):
                await clock.waiting(count)
                clock.lapse()
            await clock.waiting(6)
            github.down = set()
            clock.lapse()
            await clock.waiting(7)

        assert github.checks == 7
        assert clock.waits == [60, 120, 300, 300, 300, 300, 3600]
        assert checker.latest == "3.3.0"
        assert _ladder_reasons(caplog) == [
            "A releases feed could not be fetched; checking again 1, 3, 8 "
            "minutes from now, then every 5 minutes until it answers"
        ]

    async def test_an_unreachable_app_feed_alone_is_tried_again(self, github, clock):
        github.down = {github.web}
        checker = UpdateChecker()
        async with _ticking(checker):
            await clock.waiting(1)
            assert checker.latest == "3.3.0"
            assert checker.latest_web is None
            github.down = set()
            clock.lapse()
            await clock.waiting(2)

        assert clock.waits == [60, 3600]
        assert checker.latest_web == "0.21.2"

    async def test_a_feed_without_a_server_release_starts_no_ladder(
        self, github, clock, caplog
    ):
        caplog.set_level("INFO", logger=update_check.__name__)
        github.down = set()
        github.feed = _feed("kalinka-renderer-v0.2.0", "v0.21.2")
        checker = UpdateChecker()
        async with _ticking(checker):
            await clock.waiting(1)

        assert clock.waits == [3600]
        assert checker.latest is None
        assert _ladder_reasons(caplog) == []

    async def test_a_check_that_fetches_both_feeds_starts_it_over(
        self, github, clock
    ):
        checker = UpdateChecker()
        async with _ticking(checker):
            await clock.waiting(1)
            clock.lapse()
            await clock.waiting(2)
            github.down = set()
            clock.lapse()
            await clock.waiting(3)
            github.down = {github.bundle}
            clock.lapse()
            await clock.waiting(4)

        assert clock.waits == [60, 120, 3600, 60]
        assert checker.latest == "3.3.0"

    async def test_a_wake_checks_at_once_and_starts_it_over(self, github, clock):
        checker = UpdateChecker()
        async with _ticking(checker):
            await clock.waiting(1)
            clock.lapse()
            await clock.waiting(2)
            checker.wake()
            await clock.waiting(3)

        assert github.checks == 3
        assert clock.waits == [60, 120, 60]

    async def test_a_feed_that_stays_unreachable_is_warned_of_once(
        self, github, clock, caplog
    ):
        caplog.set_level("DEBUG", logger=update_check.__name__)
        checker = UpdateChecker()
        async with _ticking(checker):
            await clock.waiting(1)
            clock.lapse()
            await clock.waiting(2)
            clock.lapse()
            await clock.waiting(3)
            github.down = set()
            clock.lapse()
            await clock.waiting(4)
            github.down = {github.bundle}
            clock.lapse()
            await clock.waiting(5)

        failures = [
            r for r in caplog.records if r.getMessage().startswith("Release feed")
        ]
        warned = [r.getMessage() for r in failures if r.levelno == logging.WARNING]
        assert sorted(warned) == sorted(
            f"Release feed lookup failed: {repo} unreachable"
            for repo in (github.bundle, github.bundle, github.web)
        )
        assert sum(r.levelno == logging.DEBUG for r in failures) == 4

    async def test_a_page_that_is_no_feed_is_tried_again(self, github, clock):
        github.down = set()
        github.feed = "<html>Sign in to the Wi-Fi"
        checker = UpdateChecker()
        async with _ticking(checker):
            await clock.waiting(1)
            github.feed = _feed("kalinka-v3.3.0", "v0.21.2")
            clock.lapse()
            await clock.waiting(2)

        assert clock.waits == [60, 3600]
        assert checker.latest == "3.3.0"

    async def test_turned_back_on_it_warns_of_a_feed_still_down(
        self, github, clock, caplog
    ):
        caplog.set_level("DEBUG", logger=update_check.__name__)
        switch = [True]
        checker = UpdateChecker()
        async with _ticking(checker, enabled=lambda: switch[0]):
            await clock.waiting(1)
            switch[0] = False
            clock.lapse()
            await clock.waiting(2)
            switch[0] = True
            checker.wake()
            await clock.waiting(3)

        warned = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("Release feed")
            and r.levelno == logging.WARNING
        ]
        assert len(warned) == 4

    async def test_switched_off_it_asks_github_nothing_and_waits_the_hour(
        self, github, clock
    ):
        switch = [True]
        checker = UpdateChecker()
        async with _ticking(checker, enabled=lambda: switch[0]):
            await clock.waiting(1)
            switch[0] = False
            clock.lapse()
            await clock.waiting(2)
            checker.wake()
            await clock.waiting(3)

        assert sorted(github.asked) == sorted([github.bundle, github.web])
        assert clock.waits == [60, 3600, 3600]
