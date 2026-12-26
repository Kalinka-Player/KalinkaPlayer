"""U: the upgrade itself, and I: the new image. PROTOCOL.md lists the items."""

from __future__ import annotations

import pytest

from machine import SERVICES
from streamer import Streamer
from subject import FRESH, UPGRADED, Subject


#: What an image build saves when it is given test packages.
_TEST_IMAGE_SETTINGS = {
    "base_config.server.auto_upgrade": False,
    "input_modules.bluetooth.enabled": True,
    "input_modules.airplay.enabled": True,
}


def _not_the_candidates(subject: Subject, installed: dict[str, str]) -> list[str]:
    return [f"{name} is {installed.get(name, 'not installed')}, not {version}"
            for name, version in subject.candidate.package_versions().items()
            if installed.get(name) != version]


@pytest.mark.item("U1", "The streamer offers the update, with every component that changed")
@pytest.mark.stages(UPGRADED)
def test_the_update_is_offered(subject: Subject):
    offer = subject.upgrade.offer
    assert offer["upgrade_supported"] and offer["update_available"]
    fields = {"renderer": "renderer_latest_version", "supervisor": "supervisor_latest_version",
              "web": "web_latest_version", "bundle": "latest_version"}
    offered = {train: offer[field] for train, field in fields.items()}
    expected = {release.train: release.version for release in subject.candidate.releases if release.train in fields}
    assert {train: offered[train] for train in expected} == expected


@pytest.mark.item("U2", "A version nobody offered is refused")
@pytest.mark.stages(UPGRADED)
def test_another_version_is_refused(subject: Subject):
    assert subject.upgrade.wrong_version_status == 409


@pytest.mark.item("U3", "Taking the offer installs it, and the server comes back on the new version")
@pytest.mark.stages(UPGRADED)
def test_the_upgrade_succeeds(subject: Subject, streamer: Streamer):
    assert subject.upgrade.result == "success", subject.upgrade.journal[-6000:]
    bundle = subject.candidate.release("bundle")
    if bundle is not None:
        assert streamer.get("/server/version")["server_version"] == bundle.version


@pytest.mark.item("U4", "Every package on the box is the candidate's, and the server runs what is installed")
@pytest.mark.stages(UPGRADED)
def test_every_package_is_the_candidates(subject: Subject):
    installed = subject.machine.installed_packages()
    assert not _not_the_candidates(subject, installed)
    listed = subject.machine.run("/opt/kalinka/venv/bin/pip list --format=freeze --disable-pip-version-check")
    running = dict(line.split("==", 1) for line in listed.splitlines() if line.startswith("kalinka-"))
    stale = [f"{name} {version}, packaged {installed[name]}" for name, version in running.items()
             if name in installed and installed[name] != version]
    assert running and not stale


@pytest.mark.item("U5", "Nothing more is offered afterwards")
@pytest.mark.stages(UPGRADED)
def test_nothing_more_is_offered(streamer: Streamer):
    update = streamer.get("/server/update")
    assert not update["update_available"], update


@pytest.mark.item("I1", "The new image holds the candidate's packages")
@pytest.mark.stages(FRESH)
def test_the_image_holds_the_candidate(subject: Subject):
    assert not _not_the_candidates(subject, subject.pristine.packages)


@pytest.mark.item("I2", "Everything the image should start is enabled, and all of it started")
@pytest.mark.stages(FRESH)
def test_the_image_starts_everything(subject: Subject):
    assert not {*SERVICES, "kalinka-upgrade.path"} - set(subject.pristine.enabled_units)
    assert not subject.pristine.failed_units


@pytest.mark.item("I3", "Nothing of the build or of the test is in the image")
@pytest.mark.stages(FRESH)
def test_the_image_keeps_nothing_of_the_build(subject: Subject):
    assert not subject.pristine.authorities
    assert not [line for line in subject.pristine.hosts.splitlines() if "github" in line or "kalinkaplayer" in line]


@pytest.mark.item("I4", "A new image starts with the default settings and offers no update")
@pytest.mark.stages(FRESH)
def test_a_new_image_has_the_defaults(subject: Subject, streamer: Streamer):
    expected = _TEST_IMAGE_SETTINGS if subject.pristine.from_test_packages else {}
    chosen = {path: value for path, value in subject.pristine.saved_settings.items() if value is not None}
    assert not {path: value for path, value in chosen.items() if path not in expected or expected[path] is not value}
    assert not streamer.get("/server/update")["update_available"]
