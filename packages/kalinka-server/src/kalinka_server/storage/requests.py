"""Mount requests handed to the root helper, and what it made of them."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import threading
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import AsyncIterator, Optional

from kalinka_plugin_sdk import paths

from .smb import ShareRequest


def requests_dir() -> str:
    return os.path.join(paths.prefix(), "run", "kalinka-mounts", "requests")


def results_dir() -> str:
    return os.path.join(paths.prefix(), "run", "kalinka-mounts", "results")

#: A request the helper has not answered by then is reported as failed: on a
#: plain install without the units nothing will ever answer it. Requests run
#: one at a time, so the wait counts from the helper's last answer too, and a
#: share that is away retries for a minute.
ANSWER_TIMEOUT_S = 150.0

#: The answer to a request that could not be handed to the helper at all.
UNSENT = "Kalinka could not reach its mount helper"

#: The answer to a request the helper let time out.
UNANSWERED = "The mount helper did not answer"


@dataclass(frozen=True)
class RequestOutcome:
    """The helper's answer to the last request for one volume.

    @param seq The sequence of the request it answers.
    """

    ok: bool
    error: Optional[str]
    at: float
    seq: str = ""


class MountRequests:
    """Writes requests where ``kalinka-mounts.path`` notices them.

    Each request is a file of its own, ``<sequence>.<volume id>.json``, so
    two asked one after the other, as a remount's unmount and mount are, both
    reach the helper and in that order. The helper's result names the
    sequence it answers.

    @note Thread-safe.
    """

    def __init__(self, requests: Optional[str] = None, results: Optional[str] = None):
        self._requests_dir = requests or requests_dir()
        self._results_dir = results or results_dir()
        self._sent: dict[str, tuple[str, float]] = {}
        self._unsent: dict[str, RequestOutcome] = {}
        self._last = 0
        self._lock = threading.Lock()

    def available(self) -> bool:
        """Whether a helper takes requests here: only the package makes the
        directory it watches."""
        return os.path.isdir(self._requests_dir)

    def mount(self, volume_id: str, fstype: str, source: str, options: list[str]) -> None:
        self._write(
            volume_id,
            {"action": "mount", "fstype": fstype, "source": source, "options": options},
        )

    @asynccontextmanager
    async def mount_smb(self, volume_id: str, login: ShareRequest) -> AsyncIterator[None]:
        """Give the root helper one chance to collect this mount's login."""
        path = os.path.join(self._requests_dir, f".{volume_id}.sock")
        sent = False

        def deliver(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal sent
            try:
                peer = writer.get_extra_info("socket").getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
                )
                if sent or struct.unpack("3i", peer)[1] != 0:
                    return
                sent = True
                user = login.username or "guest"
                writer.write(f"username={user}\npassword={login.password.get_secret_value()}\n".encode())
            finally:
                writer.close()

        server = await asyncio.start_unix_server(deliver, path=path)
        try:
            async with server:
                self._write(volume_id, {
                    "action": "mount", "fstype": "cifs", "source": login.source, "port": login.port,
                })
                yield
        finally:
            with suppress(FileNotFoundError):
                os.unlink(path)

    def unmount(self, volume_id: str, eject: bool = False) -> None:
        self._write(volume_id, {"action": "unmount", "eject": eject})

    def _write(self, volume_id: str, body: dict) -> None:
        with self._lock:
            self._last = max(time.time_ns(), self._last + 1)
            seq = f"{self._last:020d}"
            name = f"{seq}.{volume_id}.json"
            partial = os.path.join(self._requests_dir, f".{name}.part")
            self._sent[volume_id] = (seq, time.time())
            try:
                with open(partial, "w", encoding="utf-8") as f:
                    json.dump({"id": volume_id, "seq": seq, **body}, f)
                os.replace(partial, os.path.join(self._requests_dir, name))
            except OSError:
                self._unsent[volume_id] = RequestOutcome(False, UNSENT, time.time(), seq)
                raise

    def forget(self, volume_id: str) -> None:
        """Stop tracking a one-use request once no caller needs its result."""
        with self._lock:
            self._sent.pop(volume_id, None)
            self._unsent.pop(volume_id, None)

    def pending(self, volume_id: str) -> bool:
        """Whether a request is out and neither answered nor timed out."""
        sent = self._sent.get(volume_id)
        if sent is None:
            return False
        seq, at = sent
        answered = self._answer(volume_id)
        if answered is not None and answered.seq >= seq:
            return False
        return not self._overdue(at)

    def busy(self) -> bool:
        """Whether any request is out, for whichever volume."""
        with self._lock:
            asked = list(self._sent)
        return any(self.pending(volume_id) for volume_id in asked)

    def queued(self, volume_id: str) -> bool:
        """Whether the last request for ``volume_id`` still waits in the
        helper's directory, timed out or not: the helper takes each one away
        once it has run it."""
        sent = self._sent.get(volume_id)
        return sent is not None and os.path.exists(os.path.join(self._requests_dir, f"{sent[0]}.{volume_id}.json"))

    def outcome(self, volume_id: str) -> Optional[RequestOutcome]:
        """The helper's last answer for ``volume_id``, or a timeout once the
        request has waited too long; None when nothing was asked."""
        answered = self._answer(volume_id)
        sent = self._sent.get(volume_id)
        if sent is not None and (answered is None or answered.seq < sent[0]):
            if self._overdue(sent[1]):
                return RequestOutcome(False, UNANSWERED, sent[1], sent[0])
            return None
        return answered

    def _overdue(self, sent_at: float) -> bool:
        """Whether a request sent at ``sent_at`` has waited too long: since it
        was sent, and since the helper last answered any, as one queued
        behind a slow mount waits its turn."""
        try:
            answered_at = os.stat(self._results_dir).st_mtime
        except OSError:
            answered_at = 0.0
        return time.time() - max(sent_at, answered_at) >= ANSWER_TIMEOUT_S

    def _answer(self, volume_id: str) -> Optional[RequestOutcome]:
        written = self._written_answer(volume_id)
        unsent = self._unsent.get(volume_id)
        if unsent is not None and (written is None or written.seq < unsent.seq):
            return unsent
        return written

    def _written_answer(self, volume_id: str) -> Optional[RequestOutcome]:
        path = os.path.join(self._results_dir, f"{volume_id}.json")
        try:
            with open(path, encoding="utf-8") as f:
                result = json.load(f)
            return RequestOutcome(
                bool(result.get("ok")),
                result.get("error"),
                float(result.get("at", 0)),
                str(result.get("seq", "")),
            )
        except (OSError, ValueError, TypeError, AttributeError):
            return None
