"""The stages of the release test, each taking a box from one known state to
the next and checking it there.

On virtual machines every state is a disk of its own, so a stage can be run
again without the ones before it. A Raspberry Pi has one card, so there the
stages follow each other.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

import library
import owner
from backup import RECOVERY_KEY, download_backup, recovery_key_path, restore_backup
from candidate import MANIFEST, Candidate
from checking import run_checks
from compare import new_faults
from image import build_image
from machine import CARD_SETTINGS, Login, Machine, VirtualMachine, first_boot, overlay, write_card
from owner import Belongings
from published import published_image
from release_host import ReleaseHost
from report import has_regressions, load_results, render
from samba import SambaShare
from server_instance import free_port
from sound import SoundCard
from streamer import Streamer
from subject import (
    BASELINE, FRESH, RESTORED, RESULTS, UPGRADED, UPGRADED_PUBLISHED_INSTALLER, Subject, application_key,
    look_at_new_image, read_state,
)
from upgrade import upgrade_through_kalinka

logger = logging.getLogger(__name__)

_DISK_GB = 24
CACHE = Path(os.environ.get("KALINKA_RELEASE_TEST_CACHE", "~/.cache/kalinka-release-test")).expanduser()
RECORDINGS_CACHE = Path(os.environ.get("KALINKA_SYSTEM_TEST_CACHE", "~/.cache/kalinka-system-test")).expanduser()


@dataclass(frozen=True)
class Options:
    baseline: str
    promote_installer: bool = True
    box: Optional[str] = None
    only: Optional[str] = None


@dataclass(frozen=True)
class Workspace:
    """Where everything of a run is kept."""

    root: Path

    @property
    def candidate(self) -> Path:
        return self.root / "candidate"

    @property
    def music(self) -> Path:
        return self.root / "music"

    @property
    def share(self) -> Path:
        return self.root / "share"

    @property
    def disks(self) -> Path:
        return self.root / "disks"

    @property
    def belongings(self) -> Path:
        return self.root / "belongings.json"

    @property
    def before(self) -> Path:
        return self.root / "state-before.json"

    @property
    def after(self) -> Path:
        return self.root / "state-after.json"

    @property
    def known_faults(self) -> Path:
        return self.root / "faults-baseline.json"

    @property
    def backup(self) -> Path:
        return self.root / "before.kalinka"

    @property
    def recovery_key(self) -> Path:
        return self.root / RECOVERY_KEY

    @property
    def image(self) -> Path:
        return self.root / "image"

    @property
    def built_image(self) -> Path:
        built = next(self.image.glob("*.img"), None)
        if built is None:
            raise SystemExit("there is no image of the candidate yet: run the image stage first")
        return built

    @property
    def card(self) -> Path:
        """What to copy onto a real card's boot partition before its first start."""
        return self.root / "card"

    @property
    def baseline_version(self) -> Path:
        return self.root / "baseline-version"

    def results(self, stage: str) -> Path:
        return self.root / "results" / f"{stage}.json"

    def load_candidate(self) -> Candidate:
        if not (self.candidate / MANIFEST).exists():
            raise SystemExit("there is no candidate yet: run the build stage first")
        return Candidate.load(self.candidate)

    def forget(self, *stages: str) -> None:
        """Drop the results of these stages, and what they left for others to compare with."""
        left = {BASELINE: self.known_faults, UPGRADED: self.after}
        for stage in stages:
            self.results(stage).unlink(missing_ok=True)
            if stage in left:
                left[stage].unlink(missing_ok=True)

    def forget_image(self) -> None:
        """Drop the built image and what was found on the box it became."""
        for file in self.image.glob("*.img*"):
            file.unlink()
        self.forget(FRESH, RESTORED)

    def forget_candidate(self) -> None:
        """Drop everything that came of the candidate built last."""
        self.forget(UPGRADED, UPGRADED_PUBLISHED_INSTALLER)
        self.forget_image()

    def remember_faults(self, logged: list[str], *, partial: bool) -> None:
        """Keep what the version users have logs. ``partial`` when only some
        checks ran: they add to what is known and never make up all of it."""
        if partial:
            if not self.known_faults.exists():
                return
            known = json.loads(self.known_faults.read_text())
            logged = known + new_faults(known, logged)
        self.known_faults.write_text(json.dumps(logged, indent=1))

    def write_report(self) -> tuple[Path, bool]:
        by_stage = {stage: load_results(self.results(stage)) for stage in RESULTS if self.results(stage).exists()}
        baseline = self.baseline_version.read_text().strip() if self.baseline_version.exists() else None
        path = self.root / "REPORT.md"
        path.write_text(render(self.load_candidate(), baseline, by_stage))
        return path, has_regressions(by_stage)


class Bench:
    """What every stage works with: the release host, the network share, and
    the machine under test. Leaving the block stops them all."""

    def __init__(self, workspace: Workspace, options: Options, checkout: Path) -> None:
        self._workspace = workspace
        self._options = options
        self._checkout = checkout
        self._resources = ExitStack()
        self._login = Login.create(workspace.root / "login")
        self._candidate = workspace.load_candidate()

    def __enter__(self) -> "Bench":
        w = self._workspace
        w.results(BASELINE).parent.mkdir(parents=True, exist_ok=True)
        library.write_library(w.music, w.share, RECORDINGS_CACHE)
        # One for each work folder: the next run there also clears away a killed one's.
        name = f"kalinka-release-test-smb-{hashlib.sha256(str(w.root).encode()).hexdigest()[:8]}"
        self._share = SambaShare(w.share, free_port(), name)
        self._share.start()
        self._resources.callback(self._share.stop)
        return self

    def __exit__(self, *exc_info) -> None:
        self._resources.close()

    def _release_host(self) -> ReleaseHost:
        """A host of its own for each stage: one that has not released the candidate yet."""
        w = self._workspace
        return ReleaseHost(self._candidate, self._checkout, w.root, CACHE / "upstream",
                           promote_installer=self._options.promote_installer)

    @contextmanager
    def _connected(self, machine: Machine, *, released: bool = False) -> Iterator[tuple[ReleaseHost, Streamer]]:
        """The box with the release host for GitHub and the test's share in
        reach, put back afterwards. ``released`` has the candidate out already."""
        with self._release_host() as host:
            if released:
                host.publish()
            machine.open_tunnel(owner.SHARE_PORT, self._share.port)
            with host.answering(machine):
                yield host, Streamer(machine.base_url)

    @contextmanager
    def _started(self, name: str, backing: Path) -> Iterator[Machine]:
        """The box as ``backing`` left it, on a disk of its own; a real box as
        it stands. Switched off again after the block."""
        if self._options.box:
            machine = Machine(self._options.box, self._login)
        else:
            disk = overlay(backing, self._workspace.disks / f"{name}.qcow2")
            machine = VirtualMachine(disk, self._login, self._workspace.disks / f"{name}-run")
        try:
            machine.start()
            machine.wait_for_login()
            machine.wait_for_server()
            yield machine
        finally:
            machine.stop()

    @contextmanager
    def _first_started(self, name: str, image: Callable[[], Path], *,
                       restoring: bool = False) -> Iterator[tuple[Machine, str]]:
        """A new installation of ``image`` and its server's version, switched
        off again after the block. On a real box that is the card its owner
        wrote and put in."""
        w = self._workspace
        write_card_files(w, self._login, restoring=restoring)
        if self._options.box:
            machine = Machine(self._options.box, self._login)
        else:
            disk = w.disks / f"{name}.raw"
            write_card(image(), disk, _DISK_GB, {file.name: file.read_bytes() for file in w.card.iterdir()})
            machine = VirtualMachine(disk, self._login, w.disks / f"{name}-run")
        try:
            yield machine, first_boot(machine)
        finally:
            machine.stop()

    def _subject(self, stage: str, machine: Machine, streamer: Streamer, host: ReleaseHost, **known) -> Subject:
        sound = SoundCard(machine.sound) if isinstance(machine, VirtualMachine) else None
        known.setdefault("log_cursor", machine.log_cursor())
        if stage != BASELINE and self._workspace.known_faults.exists():
            known["known_faults"] = json.loads(self._workspace.known_faults.read_text())
        key = application_key(machine)
        if stage != BASELINE and self._candidate.acoustid_key and not key:
            raise RuntimeError("the candidate was built with AcoustID's application key, but the box has none")
        credentials = (self._share.PASSWORD, owner.LEGACY_ACOUSTID_KEY, *filter(None, [key]))
        return Subject(stage, machine, streamer, sound, host, machine.wait_for_server(), credentials=credentials, **known)

    def _left_by_owner(self, machine: Machine, streamer: Streamer) -> dict:
        """What the checks compare with how the owner left things. Waits until
        whatever the box does by itself after an upgrade or a restore is done."""
        streamer.await_library(library.TRACK_COUNT)
        streamer.await_smart_search(retried=True)
        streamer.await_own_renderer()
        w = self._workspace
        return {"belongings": Belongings.load(w.belongings), "before": json.loads(w.before.read_text()),
                "after": read_state(machine), "queue_on_arrival": streamer.queue()}

    def _begin(self, *stages: str) -> None:
        """Forget how these went before. A run of chosen checks only adds to that."""
        if not self._options.only:
            self._workspace.forget(*stages)

    def _check(self, subject: Subject, kept_as: Optional[str] = None) -> None:
        run_checks(subject, self._workspace.results(kept_as or subject.stage), self._options.only)

    def _use(self, machine: Machine, streamer: Streamer) -> str:
        """Set the box up and let it take its library in. Returns its renderer's id."""
        renderer_id = owner.configure(streamer, self._share.USERNAME, self._share.PASSWORD)
        machine.run("systemctl stop kalinka.service")
        machine.upload(self._workspace.music, library.MUSIC_DIR)
        # Smart Search's packages install as the server starts.
        machine.run("systemctl restart kalinka.service kalinka-renderer.service", timeout=1800)
        machine.wait_for_server()
        streamer.await_library(library.TRACK_COUNT)
        logger.info("the library is indexed")
        streamer.await_smart_search()
        logger.info("Smart Search has analysed it")
        streamer.await_own_renderer()
        return renderer_id

    def seed(self) -> None:
        w = self._workspace
        w.forget(*RESULTS)
        w.baseline_version.unlink(missing_ok=True)
        with self._first_started("published", self._published_image) as (machine, version):
            w.baseline_version.write_text(version + "\n")
            with self._connected(machine) as (_, streamer):
                renderer_id = self._use(machine, streamer)
                belongings = owner.collect_things(streamer, renderer_id)
                belongings.save(w.belongings)
                download_backup(machine, w.backup)
                machine.download(recovery_key_path(machine), w.recovery_key)
                w.recovery_key.chmod(0o600)
                w.before.write_text(json.dumps(read_state(machine), ensure_ascii=False))

    def baseline(self) -> None:
        """Check the version users have, so what already fails is known. On a
        disk of its own, as the checks add and remove things."""
        if self._options.box:
            raise SystemExit("a real box has one card, which the checks would change: run baseline on a virtual machine")
        self._begin(BASELINE)
        with self._started("baseline", self._workspace.disks / "published.raw") as machine:
            with self._connected(machine) as (host, streamer):
                streamer.await_own_renderer()
                subject = self._subject(BASELINE, machine, streamer, host)
                self._check(subject)
                self._workspace.remember_faults(machine.faults(subject.log_cursor), partial=bool(self._options.only))

    def upgrade(self) -> None:
        w = self._workspace
        kept_as = UPGRADED if self._options.promote_installer else UPGRADED_PUBLISHED_INSTALLER
        self._begin(kept_as)
        with self._started("upgraded", w.disks / "published.raw") as machine:
            with self._connected(machine) as (host, streamer):
                record = upgrade_through_kalinka(machine, streamer, host)
                left = self._left_by_owner(machine, streamer)
                w.after.write_text(json.dumps(left["after"], ensure_ascii=False))
                self._check(self._subject(UPGRADED, machine, streamer, host, upgrade=record,
                                          log_cursor=record.log_cursor, **left), kept_as)

    def _published_image(self) -> Path:
        return published_image(self._options.baseline, CACHE / "images")

    def image(self) -> None:
        w = self._workspace
        w.forget_image()
        with self._release_host() as host:
            host.publish()
            build_image(host.candidate, self._checkout, host, self._published_image(), w.image, self._login)

    def fresh(self) -> None:
        w = self._workspace
        self._begin(FRESH, RESTORED)
        with self._first_started("fresh", lambda: w.built_image, restoring=True) as (machine, _):
            pristine = look_at_new_image(machine)
            with self._connected(machine, released=True) as (host, streamer):
                self._use(machine, streamer)
                self._check(self._subject(
                    FRESH, machine, streamer, host, pristine=pristine,
                    upgraded_state=json.loads(w.after.read_text()) if w.after.exists() else None,
                ))
                # Something the backup has to undo.
                streamer.change_settings({"base_config.server.service_name": "Not Restored Yet"})
                streamer.put("/queue/clear")
                restore_backup(machine, w.backup)
                self._check(self._subject(RESTORED, machine, streamer, host, **self._left_by_owner(machine, streamer)))


def write_card_files(workspace: Workspace, login: Login, *, restoring: bool) -> None:
    """Fill ``workspace.card``: the login and, as docs/backup.md has it, the
    old box's recovery key for a card that will take its backup."""
    workspace.card.mkdir(parents=True, exist_ok=True, mode=0o700)
    (workspace.card / CARD_SETTINGS).write_text(login.card_settings())
    key = workspace.card / RECOVERY_KEY
    key.unlink(missing_ok=True)
    if restoring:
        key.write_bytes(workspace.recovery_key.read_bytes())
