"""A library's first scan, ordered after its folders are watched."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Iterable, Optional, Set


class StartupWalk:
    """Orders the first scan of a library after its folders are watched.

    A watch reports only what changes once it is armed, and a walk sees
    only what is there when it lists each folder. A folder armed after the
    first scan's walk began may have changed unseen in between, so the
    watcher walks it again to make sure. Armed before the walk began, the
    walk and the watch between them see everything, and that second walk of
    every folder is not needed: on a share it is a round trip per file. That
    holds only for a folder the first scan went on to index, so the watcher
    learns which once the scan has ended, and walks the rest again.

    The first scan waits no longer than ``wait`` seconds for the watches.

    @note Used from one event loop, by the first scan and by the watcher's
        first arming of each folder.
    """

    def __init__(self, wait: float = 10.0):
        self._wait = wait
        self._arming = 0
        self._armed = asyncio.Event()
        self._walk_began = False
        self._first_scan_ended = False
        self._walking: Set[str] = set()
        self._indexed: Set[str] = set()

    def expect(self, storages: int) -> None:
        """Say how many storages will arm their folders; with none, the
        first scan need not wait."""
        self._arming = storages
        if storages <= 0:
            self._armed.set()

    def armed(self) -> None:
        """One storage has armed what it could of its folders."""
        self._arming -= 1
        if self._arming <= 0:
            self._armed.set()

    async def until_armed(self) -> None:
        """Wait until every storage has armed its folders, or no longer."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._armed.wait(), self._wait)

    @property
    def walk_has_begun(self) -> bool:
        return self._walk_began

    def walk_begins(self, roots: Iterable[str]) -> None:
        """The first scan's walk begins, over ``roots``; later scans' walks
        are no matter."""
        if not self._walk_began:
            self._walking = set(roots)
            self._walk_began = True

    def indexed(self, roots: Iterable[str]) -> None:
        """The first scan has indexed every file its walk found under
        ``roots``; later scans' are no matter."""
        if not self._first_scan_ended:
            self._indexed |= self._walking & set(roots)

    def scan_ends(self) -> None:
        """A scan has ended, whether or not it finished; only the first
        one's end counts."""
        self._first_scan_ended = True

    def missed(self, roots: Iterable[str]) -> Optional[Set[str]]:
        """Which of ``roots``, armed before the first walk began, the first
        scan did not index; None until that scan has ended. Each folder is
        answered for once: one armed again later may have missed changes
        meanwhile."""
        if not self._first_scan_ended:
            return None
        asked = set(roots)
        covered = self._indexed & asked
        self._indexed -= covered
        return asked - covered
