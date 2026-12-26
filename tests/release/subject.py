"""What one stage of the test looks at: the box as it is now, and everything
known about how it was before."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from candidate import Candidate
from machine import Machine
from owner import Belongings
from release_host import ReleaseHost
from sound import SoundCard
from streamer import Streamer
from upgrade import UpgradeRecord

#: The stages, in the order they run. Each names the box its checks look at.
BASELINE = "baseline"
UPGRADED = "upgraded"
FRESH = "fresh"
RESTORED = "restored"
STAGES = (BASELINE, UPGRADED, FRESH, RESTORED)
#: The upgraded box again, where the installer was the one the website serves today.
UPGRADED_PUBLISHED_INSTALLER = "upgraded-published-installer"
#: What results are kept under, in the order the report has them.
RESULTS = (BASELINE, UPGRADED, UPGRADED_PUBLISHED_INSTALLER, FRESH, RESTORED)

_APPLICATION_KEY = "/opt/kalinka/venv/lib/python3*/site-packages/kalinka_plugin_localfiles/acoustid-app-key"
_READ_STATE = Path(__file__).with_name("on_box") / "read_state.py"


@dataclass(frozen=True)
class PristineImage:
    """A new image after its first start, before anything was set up on it."""

    packages: dict[str, str]
    #: Settings saved without anyone changing one.
    saved_settings: dict[str, Any]
    authorities: list[str]
    hosts: str
    failed_units: list[str]
    enabled_units: list[str]
    #: Whether it was built with TEST_DEBS_DIR, which also changes some settings.
    from_test_packages: bool


@dataclass
class Subject:
    stage: str
    machine: Machine
    streamer: Streamer
    #: None where nothing records what the sound card plays, as on a Raspberry Pi.
    sound: Optional[SoundCard]
    host: ReleaseHost
    server_version: str
    #: Where the journal was when what this stage is about began.
    log_cursor: str
    #: Text no log may hold.
    credentials: tuple[str, ...] = field(repr=False, default=())
    #: What the services of the version users have logged during the same checks.
    known_faults: Optional[list[str]] = None
    belongings: Optional[Belongings] = None
    #: :func:`read_state` before the upgrade, and once the box had settled after it.
    before: Optional[dict[str, Any]] = None
    after: Optional[dict[str, Any]] = None
    #: The queue as the owner finds it, before a check has touched it.
    queue_on_arrival: Optional[dict[str, Any]] = None
    #: :func:`read_state` of the upgraded box, for comparing a new one with.
    upgraded_state: Optional[dict[str, Any]] = None
    upgrade: Optional[UpgradeRecord] = None
    #: What the image was like before the test touched it.
    pristine: Optional[PristineImage] = None

    @property
    def candidate(self) -> Candidate:
        return self.host.candidate


def look_at_new_image(machine: Machine) -> PristineImage:
    return PristineImage(
        packages=machine.installed_packages(),
        saved_settings=read_state(machine)["settings"],
        authorities=machine.run("ls /usr/local/share/ca-certificates").split(),
        hosts=machine.run("cat /etc/hosts"),
        failed_units=failed_units(machine),
        enabled_units=machine.run("systemctl list-unit-files --state=enabled --no-legend | awk '{print $1}'").split(),
        from_test_packages=machine.succeeds("test -e /usr/share/kalinka/test-packages.tsv"),
    )


def application_key(machine: Machine) -> str:
    """AcoustID's application key as the installed package has it, empty in a build without one."""
    return machine.run(f"cat {_APPLICATION_KEY}", check=False).strip()


def failed_units(machine: Machine) -> list[str]:
    return machine.run("systemctl list-units --failed --plain --no-legend | awk '{print $1}'").split()


def read_state(machine: Machine) -> dict[str, Any]:
    """Every database's health and contents, and the saved settings."""
    # As the server's own account: only that may read its key, and root would leave files it cannot write.
    command = "runuser -u kalusr -- /opt/kalinka/venv/bin/python -"
    return json.loads(machine.run(command, input=_READ_STATE.read_bytes(), timeout=900))
