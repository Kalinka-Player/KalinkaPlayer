"""The upgrade as its owner makes it: the streamer notices the release, offers
it, and installs it when the offer is taken in the app."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from machine import Machine
from release_host import ReleaseHost
from streamer import Streamer
from waiting import wait_until

logger = logging.getLogger(__name__)

UNIT = "kalinka-upgrade.service"
#: Packages, wheels and a new environment take a Raspberry Pi a good while.
_UPGRADE_TIMEOUT_S = 2400.0
_OFFER_TIMEOUT_S = 180.0


@dataclass(frozen=True)
class UpgradeRecord:
    """What the streamer said and did."""

    #: ``GET /server/update`` once the candidate was out.
    offer: dict[str, Any]
    #: The answer to a request for a version nobody offered.
    wrong_version_status: int
    #: When it started, as journalctl's ``--since`` takes it.
    since: str
    seconds: float
    #: How systemd says the installer ended; ``success`` is the good one.
    result: str
    journal: str
    #: Where the journal was before.
    log_cursor: str


def _unit_state(machine: Machine) -> dict[str, str]:
    shown = machine.run(f"systemctl show {UNIT} -p ActiveState,Result,InactiveExitTimestampMonotonic")
    return dict(line.split("=", 1) for line in shown.splitlines())


def upgrade_through_kalinka(machine: Machine, streamer: Streamer, host: ReleaseHost) -> UpgradeRecord:
    host.publish()
    log_cursor = machine.log_cursor()
    # Core reads the release feeds as it starts, and then once an hour.
    machine.run("systemctl restart kalinka.service", timeout=900)
    machine.wait_for_server()
    bundle = host.candidate.release("bundle")
    expected = bundle.version if bundle else None

    def offered() -> bool:
        update = streamer.get("/server/update")
        return bool(update["update_available"]) and expected in (None, update["latest_version"])

    wait_until(offered, timeout=_OFFER_TIMEOUT_S, what="the streamer to offer the candidate",
               progress=lambda: str(streamer.get("/server/update")))
    streamer.await_own_renderer()
    offer = streamer.get("/server/update")
    wrong = streamer.raw("PUT", "/server/upgrade", json={"version": "999.0.0"}).status_code

    since = machine.run("date '+%Y-%m-%d %H:%M:%S'").strip()
    before = _unit_state(machine)["InactiveExitTimestampMonotonic"]
    started = time.monotonic()
    # Last, as one can connect at any time where nothing keeps them apart.
    visiting = streamer.visiting_renderers()
    if visiting:
        raise RuntimeError(f"{', '.join(visiting)} would be upgraded as well: keep other devices away from this box")
    streamer.put("/server/upgrade", json={"version": offer["latest_version"]})
    logger.info("the streamer took the upgrade to %s on", offer["latest_version"])

    def finished() -> bool:
        state = _unit_state(machine)
        return (state["InactiveExitTimestampMonotonic"] != before
                and state["ActiveState"] in ("inactive", "failed"))

    wait_until(finished, timeout=_UPGRADE_TIMEOUT_S, interval=3.0, what="the installer to finish",
               progress=lambda: machine.journal(UNIT, since).splitlines()[-1][-160:])
    machine.wait_for_server(timeout=900)
    seconds = time.monotonic() - started
    logger.info("the upgrade took %.0f s", seconds)
    return UpgradeRecord(
        offer=offer,
        wrong_version_status=wrong,
        since=since,
        seconds=seconds,
        result=_unit_state(machine)["Result"],
        journal=machine.journal(UNIT, since),
        log_cursor=log_cursor,
    )
