"""Asking again for a saved share that did not answer when the server started."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from kalinka_plugin_sdk.storage import VolumeDescriptor, VolumeState

from ..config_model import NfsMount, StorageConfig
from .requests import ANSWER_TIMEOUT_S, UNANSWERED, MountRequests, RequestOutcome

logger = logging.getLogger(__name__.split(".")[-1])

#: What mount.nfs says when the share's server will not answer.
NO_ANSWER = ("Connection refused", "timed out", "No route to host", "Network is unreachable")

#: What it says when the server's name does not resolve: a NAS saved under
#: its mDNS name has no address while it is off, nor any name before the
#: network is up.
_NOT_RESOLVED = ("Failed to resolve server", "Resource temporarily unavailable")

#: One delay per automatic retry after the startup mount.
RETRY_DELAYS_S = (30.0, 60.0, 120.0, 300.0)

#: How soon a try that is due looks again while another request is out.
BUSY_WAIT_S = 5.0

#: Calls a function once, so many seconds from now, on the event loop.
Later = Callable[[float, Callable[[], None]], asyncio.TimerHandle]


def _on_loop(delay: float, callback: Callable[[], None]) -> asyncio.TimerHandle:
    return asyncio.get_running_loop().call_later(delay, callback)


def _transient(error: Optional[str]) -> bool:
    """Whether a failed mount's words say nothing answered, which a share
    coming up later puts right by itself, rather than that it was refused."""
    if not error:
        return False
    return error == UNANSWERED or any(words in error for words in NO_ANSWER + _NOT_RESOLVED)


def _ends_tries(outcome: Optional[RequestOutcome]) -> bool:
    """Whether the helper's last answer for a share ends the tries: it
    mounted, or was refused for good."""
    return outcome is None or outcome.ok or not _transient(outcome.error)


@dataclass
class _Retry:
    tries: int = 0
    timer: Optional[asyncio.TimerHandle] = None
    #: The answer the pause follows: another one by its end is a try in itself.
    after: Optional[RequestOutcome] = None


class ShareRetries:
    """Retry an unresponsive saved NFS share once per delay in RETRY_DELAYS_S.

    A successful mount, a permanent failure, or a manual mount or unmount
    ends the retries. The share must still be configured to mount at start.
    A due retry waits up to one helper timeout for other work or for its own
    queued request. A late answer to that request counts as the retry.

    @param refresh Rebuilds the volume list soon, so the row shows a try or
        an answer nothing else would have it look for.
    @note Lives on the event loop, and its timers on the loop's clock.
    """

    def __init__(
        self,
        requests: MountRequests,
        config: Callable[[], StorageConfig],
        ask: Callable[[NfsMount], None],
        refresh: Callable[[], None],
        later: Optional[Later] = None,
    ):
        self._requests = requests
        self._config = config
        self._ask = ask
        self._refresh = refresh
        self._later = later or _on_loop
        self._retries: dict[str, _Retry] = {}

    def watch(self, record) -> None:
        """Follow the answer to the mount just asked for ``record`` at start."""
        if isinstance(record, NfsMount):
            self._retries[record.id] = _Retry()

    def follow(self, volumes: Iterable[VolumeDescriptor]) -> None:
        """Set the next try for each share whose last one found nothing
        answering, and let go of the rest. Run after every rebuild of the
        volume list."""
        mounted = {v.id for v in volumes if v.state == VolumeState.MOUNTED}
        for record_id, retry in list(self._retries.items()):
            record = self._wanted(record_id)
            if record is None or record_id in mounted:
                self.stop(record_id)
            elif retry.timer is None and not self._requests.pending(record_id):
                outcome = self._requests.outcome(record_id)
                if _ends_tries(outcome):
                    self.stop(record_id)
                else:
                    self._wait(record, retry, outcome)

    def stop(self, record_id: str) -> None:
        """Ask no more for ``record_id``, as when it is mounted by hand."""
        retry = self._retries.pop(record_id, None)
        if retry is not None and retry.timer is not None:
            retry.timer.cancel()

    def close(self) -> None:
        """Ask no more for any share, as when the server stops."""
        for record_id in list(self._retries):
            self.stop(record_id)

    def _wanted(self, record_id: str) -> Optional[NfsMount]:
        record = next((r for r in self._config().mounts if r.id == record_id), None)
        if not isinstance(record, NfsMount) or not record.at_start:
            return None
        return record if record.host and record.export else None

    def _wait(self, record: NfsMount, retry: _Retry, outcome: RequestOutcome) -> None:
        if retry.tries >= len(RETRY_DELAYS_S):
            logger.info("Stopping automatic mounts of %s:%s after the last retry", record.host, record.export)
            self.stop(record.id)
            return
        delay = RETRY_DELAYS_S[retry.tries]
        retry.tries += 1
        retry.after = outcome
        deadline = asyncio.get_running_loop().time() + delay + ANSWER_TIMEOUT_S
        retry.timer = self._later(delay, lambda: self._try(record.id, deadline))
        logger.info(
            "%s:%s did not mount: %s; trying again in %.0f s", record.host, record.export, outcome.error, delay
        )

    def _try(self, record_id: str, deadline: float) -> None:
        retry = self._retries.get(record_id)
        if retry is None:
            return
        retry.timer = None
        record = self._wanted(record_id)
        if record is None:
            self.stop(record_id)
            return
        if self._requests.busy() or self._requests.queued(record_id):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining > 0:
                retry.timer = self._later(min(BUSY_WAIT_S, remaining), lambda: self._try(record_id, deadline))
                return
            logger.info("Stopping automatic mounts of %s:%s while the helper is busy", record.host, record.export)
            self.stop(record_id)
            self._refresh()
            return
        outcome = self._requests.outcome(record_id)
        if outcome == retry.after:
            self._ask(record)
        elif _ends_tries(outcome):
            self.stop(record_id)
        else:
            self._wait(record, retry, outcome)
        # A try shows as Mounting…, and so has its answer looked for; the
        # helper's late answer to the last one came with no mount to notice.
        self._refresh()
