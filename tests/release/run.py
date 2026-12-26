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
    run.py card                     the files a Raspberry Pi's card needs

README.md says how it works and how to run it on a Raspberry Pi; PROTOCOL.md
lists what is checked and what is left to a person.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(HERE.parent / "harness"), str(HERE.parent / "system")]
sys.path[:0] = [str(path) for path in sorted(REPO_ROOT.glob("packages/kalinka-*/src"))]

from candidate import Builder, find_checkouts  # noqa: E402
from machine import Login  # noqa: E402
from stages import Bench, Options, Workspace, write_card_files  # noqa: E402
from trains import TRAINS, plan  # noqa: E402

logger = logging.getLogger("release-test")

DEFAULT_WORK = REPO_ROOT / "tmp" / "release-test"
DEFAULT_BASELINE = "kalinka-image-v4.7.0"


def _train_version(text: str) -> tuple[str, str]:
    name, _, version = text.partition("=")
    if name not in {train.name for train in TRAINS} or not version:
        raise argparse.ArgumentTypeError(f"{text!r} is not <train>=<version>, such as bundle=5.28.0")
    return name, version


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stage", choices=("all", "build", "seed", "baseline", "upgrade", "image", "fresh", "report", "card"))
    parser.add_argument("--work", type=Path, default=DEFAULT_WORK, help="where everything of a run goes")
    parser.add_argument("--ref", default="HEAD", help="the commit of this repository to test")
    parser.add_argument("--app", type=Path, help="a KalinkaAI checkout, to include the web player")
    parser.add_argument("--app-ref", default="origin/main", help="the commit of that checkout to test")
    parser.add_argument("--arch", choices=("amd64", "arm64"), default="amd64")
    parser.add_argument("--train", type=_train_version, action="append", default=[], metavar="NAME=VERSION",
                        help="release this train under this version, whether or not it changed")
    parser.add_argument("--skip-train", action="append", default=[], metavar="NAME",
                        choices=[train.name for train in TRAINS], help="keep the release users have")
    parser.add_argument("--acoustid-app-key", type=Path, metavar="FILE",
                        help="a file holding AcoustID's application key, as release builds have it")
    parser.add_argument("--baseline", default=DEFAULT_BASELINE, help="the published image to upgrade from")
    parser.add_argument("--published-installer", action="store_true",
                        help="upgrade with the installer the website serves today, not the candidate's")
    parser.add_argument("--box", metavar="ADDRESS", help="a Raspberry Pi whose card has the files of `run.py card`, not a virtual machine")
    parser.add_argument("-k", dest="only", metavar="EXPRESSION", help="only the checks pytest selects by this")
    return parser.parse_args()


def _build(arguments: argparse.Namespace, workspace: Workspace) -> None:
    checkouts = find_checkouts(REPO_ROOT, arguments.ref, arguments.app, arguments.app_ref)
    releases = plan(checkouts, dict(arguments.train), frozenset(arguments.skip_train))
    if not releases:
        raise SystemExit("nothing has changed since the last releases")
    for release in releases:
        logger.info("%s: %s after %s", release.train.name, release.version, release.published or "nothing")
    workspace.forget_candidate()
    Builder(workspace.root, arguments.arch, arguments.acoustid_app_key).build(releases, checkouts)


def main() -> int:
    arguments = _arguments()
    # Unwinds, so the machines and the share stop with it.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    workspace = Workspace(arguments.work.resolve())
    stages = ("build", "seed", "baseline", "upgrade", "image", "fresh") if arguments.stage == "all" else (arguments.stage,)
    if arguments.stage == "card":
        write_card_files(workspace, Login.create(workspace.root / "login"), restoring=workspace.recovery_key.exists())
        logger.info("copy the files in %s onto the card's boot partition before its first start", workspace.card)
        return 0
    if "build" in stages:
        _build(arguments, workspace)
    options = Options(baseline=arguments.baseline, promote_installer=not arguments.published_installer,
                      box=arguments.box, only=arguments.only)
    if arguments.stage == "build":
        return 0
    remaining = [stage for stage in stages if stage not in ("build", "report")]
    try:
        if remaining:
            with Bench(workspace, options, REPO_ROOT) as bench:
                for stage in remaining:
                    logger.info("== %s", stage)
                    getattr(bench, stage)()
    finally:
        # Also when a stage stopped halfway: the ones before it have results.
        path, regressed = workspace.write_report()
        logger.info("report: %s", path)
    return 1 if regressed else 0


if __name__ == "__main__":
    sys.exit(main())
