#!/usr/bin/env python3
"""The release system test: builds what the next release would publish, then
upgrades a used streamer to it and builds a new one from it, and checks both.

    run.py all                      every stage, on virtual machines
    run.py build                    the candidate's packages
    run.py seed                     a published image, used for a while
    run.py baseline                 the checks on it, before anything changes
    run.py upgrade                  that box, upgraded through Kalinka
    run.py image                    the candidate's own image
    run.py fresh                    that image, then the old box's backup on it
    run.py report                   the report again, from the results kept
    run.py card                     what lets the test onto a Raspberry Pi, once

Several stages can be named at once. With --box they run on a Raspberry Pi set
aside for this, whose card they erase. README.md says how it works; PROTOCOL.md
lists what is checked and what is left to a person.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(HERE.parent / "harness"), str(HERE.parent / "system")]
sys.path[:0] = [str(path) for path in sorted(REPO_ROOT.glob("packages/kalinka-*/src"))]
# The plugin's own tests know how a copy of MusicBrainz is laid out.
sys.path.append(str(REPO_ROOT / "packages/kalinka-plugin-localfiles/tests"))

from board import DEFAULT_ADDRESS, Board  # noqa: E402
from boxes import BoardAsFound, Boxes, OneBoard, VirtualBoxes  # noqa: E402
from candidate import Builder, find_checkouts  # noqa: E402
from machine import CARD_SETTINGS, Login  # noqa: E402
from stages import Bench, Options, Workspace  # noqa: E402
from trains import TRAINS, plan  # noqa: E402

logger = logging.getLogger("release-test")

DEFAULT_WORK = REPO_ROOT / "tmp" / "release-test"
#: Apart, as a Pi's results are read next to the virtual machines'.
DEFAULT_BOARD_WORK = REPO_ROOT / "tmp" / "release-test-pi"
DEFAULT_BASELINE = "kalinka-image-v4.7.0"
#: What a Raspberry Pi knows the test by. It outlasts the work folders, so a Pi is introduced once.
BOARD_ACCESS = Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser() / "kalinka-release-test"
STAGES = ("build", "seed", "baseline", "upgrade", "image", "fresh")


def _train_version(text: str) -> tuple[str, str]:
    name, _, version = text.partition("=")
    if name not in {train.name for train in TRAINS} or not version:
        raise argparse.ArgumentTypeError(f"{text!r} is not <train>=<version>, such as bundle=5.28.0")
    return name, version


def _arguments(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stages", nargs="+", metavar="stage", choices=("all", *STAGES, "report", "card"))
    parser.add_argument("--work", type=Path, help="where everything of a run goes (default: tmp/release-test,"
                                                  " and tmp/release-test-pi with --box)")
    parser.add_argument("--ref", default="HEAD", help="the commit of this repository to test")
    parser.add_argument("--app", type=Path, help="a KalinkaAI checkout, to include the web player")
    parser.add_argument("--app-ref", default="origin/main", help="the commit of that checkout to test")
    parser.add_argument("--arch", choices=("amd64", "arm64"), help="what to build for, when there is no box to ask")
    parser.add_argument("--train", type=_train_version, action="append", default=[], metavar="NAME=VERSION",
                        help="release this train under this version, whether or not it changed")
    parser.add_argument("--skip-train", action="append", default=[], metavar="NAME",
                        choices=[train.name for train in TRAINS], help="keep the release users have")
    parser.add_argument("--acoustid-app-key", type=Path, metavar="FILE",
                        help="a file holding AcoustID's application key, as release builds have it")
    parser.add_argument("--baseline", default=DEFAULT_BASELINE, help="the published image to upgrade from")
    parser.add_argument("--published-installer", action="store_true",
                        help="upgrade with the installer the website serves today, not the candidate's")
    parser.add_argument("--box", metavar="ADDRESS", nargs="?", const=DEFAULT_ADDRESS,
                        help="run on this Raspberry Pi instead of virtual machines, ERASING ITS CARD"
                             f" (default: {DEFAULT_ADDRESS})")
    parser.add_argument("--as-found", action="store_true",
                        help="with --box: upgrade the installation it has, and never write to its card")
    parser.add_argument("-k", dest="only", metavar="EXPRESSION", help="only the checks pytest selects by this")
    arguments = parser.parse_args(argv)
    if arguments.as_found and not arguments.box:
        parser.error("--as-found is about a Raspberry Pi: name it with --box")
    if arguments.work is None:
        arguments.work = DEFAULT_BOARD_WORK if arguments.box else DEFAULT_WORK
    return arguments


def _stages(named: list[str], boxes: Boxes) -> list[str]:
    """The stages to run, in their order. A box with one card has no baseline to spare."""
    if "all" in named:
        left_out = {*(() if boxes.keeps_states else ("baseline",)), *(() if boxes.takes_images else ("image", "fresh"))}
        return [stage for stage in STAGES if stage not in left_out]
    return [stage for stage in STAGES if stage in named]


def _introduce() -> None:
    """Write what gives a Raspberry Pi the test's login."""
    settings = BOARD_ACCESS / CARD_SETTINGS
    login = Login.create(BOARD_ACCESS / "login")
    settings.touch(mode=0o600)
    settings.write_text(login.card_settings())
    logger.info("copy %s onto the boot partition of the Pi's card, put the card back and start it", settings)


def _build(arguments: argparse.Namespace, workspace: Workspace, arch: str) -> None:
    checkouts = find_checkouts(REPO_ROOT, arguments.ref, arguments.app, arguments.app_ref)
    releases = plan(checkouts, dict(arguments.train), frozenset(arguments.skip_train))
    if not releases:
        raise SystemExit("nothing has changed since the last releases")
    for release in releases:
        logger.info("%s: %s after %s", release.train.name, release.version, release.published or "nothing")
    workspace.forget_candidate()
    Builder(workspace.root, arch, arguments.acoustid_app_key).build(releases, checkouts)


def _report(workspace: Workspace) -> int:
    path, regressed = workspace.write_report()
    logger.info("report: %s", path)
    return 1 if regressed else 0


def main(argv: Optional[list[str]] = None) -> int:
    arguments = _arguments(argv)
    # Unwinds, so the machines and the share stop with it.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    workspace = Workspace(arguments.work.resolve())
    if "card" in arguments.stages:
        _introduce()
        return 0
    if set(arguments.stages) == {"report"}:
        return _report(workspace)
    if arguments.box:
        login = Login.create(BOARD_ACCESS / "login")
        board = Board(arguments.box, login, workspace.root / "board")
        board.let_in()
        boxes: Boxes = BoardAsFound(board) if arguments.as_found else OneBoard(board)
        logger.info("%s runs %s", arguments.box, board.target)
    else:
        login = Login.create(workspace.root / "login")
        boxes = VirtualBoxes(workspace.disks, login)
    stages = _stages(arguments.stages, boxes)
    if "build" in stages:
        _build(arguments, workspace, boxes.target.rsplit("-", 1)[-1] if arguments.box else arguments.arch or "amd64")
        stages.remove("build")
        if not stages:
            return 0
    options = Options(baseline=arguments.baseline, promote_installer=not arguments.published_installer, only=arguments.only)
    try:
        if stages:
            with Bench(workspace, options, REPO_ROOT, login, boxes) as bench:
                for stage in stages:
                    logger.info("== %s", stage)
                    getattr(bench, stage)()
    finally:
        # Also when a stage stopped halfway: the ones before it have results.
        status = _report(workspace)
    return status


if __name__ == "__main__":
    sys.exit(main())
