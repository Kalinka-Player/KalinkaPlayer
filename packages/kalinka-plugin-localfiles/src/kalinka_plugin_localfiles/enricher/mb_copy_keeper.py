"""Keeping the MusicBrainz plugin on the local copy the settings ask for."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional, TypeVar

from ..config_model import MusicBrainzDatabaseConfig, MusicBrainzSource
from .enricher_db import AsyncEnricherDb
from .mb_catalogue import WEB_SERVICE, LocalCatalogue, WebCatalogue
from .mb_copy_state import CopyState, CopyStatus
from .mb_download import MANIFEST_URL, CopyDownload
from .mb_mirror import holds_copy, is_damage, open_mirror
from .musicbrainz_plugin import MusicBrainzPlugin
from .service_backoff import ServiceBackoff

logger = logging.getLogger(__name__.split(".")[-1])

#: What must stay free beside the copy: room for the library to grow, unless
#: the copy was asked for outright.
_RESERVE = {
    MusicBrainzSource.AUTOMATIC: 4 * 10**9,
    MusicBrainzSource.LOCAL: 256 * 10**6,
}

#: How much newer a published copy has to be to be worth its download.
_WORTH_REPLACING = timedelta(days=90)

#: How often to look for a newer copy, and how long to leave one that failed.
_DAY_S = 24 * 3600.0

#: Between attempts that get nowhere, doubling from the first to the second.
_RETRY_FIRST_S = 600.0
_RETRY_MAX_S = 6 * 3600.0

_T = TypeVar("_T")


class LocalCopyKeeper:
    """Has ``plugin`` ask the local copy of MusicBrainz while there is one,
    and the web service while there is none.

    @param plugin None when MusicBrainz is not used.
    @param backoff The enricher's.
    @param changed Called when the plugin's answers start to come from
        elsewhere, so what is still unmatched deserves another try.
    """

    def __init__(
        self,
        settings: MusicBrainzDatabaseConfig,
        plugin: Optional[MusicBrainzPlugin],
        db_manager: AsyncEnricherDb,
        backoff: ServiceBackoff,
        changed: Callable[[], None],
    ) -> None:
        self._path = settings.copy_path
        self._wanted = plugin is not None and settings.source != MusicBrainzSource.WEB
        self._plugin = plugin
        self._db_manager = db_manager
        self._backoff = backoff
        self._changed = changed
        self._download = CopyDownload(
            self._path, _RESERVE.get(settings.source, 0), MANIFEST_URL
        )
        self._copy: Optional[LocalCatalogue] = None
        self._lost = asyncio.Event()

    async def start(self) -> None:
        """Move to a copy that is already here, before anything is asked."""
        try:
            if self._wanted and await self._open():
                return
            await self._report(None)
            if not self._wanted:
                await asyncio.to_thread(self._download.discard)
        except Exception:
            logger.exception("Could not look for a local MusicBrainz copy")

    async def run(self) -> None:
        """Get the copy while there is none, and a newer one in time. Runs
        until cancelled, unless no copy is wanted."""
        retries = ServiceBackoff(_RETRY_FIRST_S, _RETRY_MAX_S)
        while self._wanted:
            had = self._download.received()
            try:
                status = await self._attempt()
            except Exception:
                logger.exception("Could not get the local MusicBrainz copy")
                status = CopyStatus(CopyState.UNAVAILABLE)
            if self._copy is not None or self._download.received() > had:
                retries.record_success("copy")
            wait = _DAY_S
            if self._copy is None:
                await self._report(status)
                wait = retries.record_failure("copy")
            try:
                await asyncio.wait_for(self._lost.wait(), wait)
            except asyncio.TimeoutError:
                continue
            await self._report(CopyStatus(CopyState.UNAVAILABLE))
            # A failing disk must not have the copy downloaded over and over.
            await asyncio.sleep(_DAY_S)
            self._lost.clear()

    async def _attempt(self) -> CopyStatus:
        """Try once to have a recent copy in use; return what keeps it from
        that when none is."""
        if self._copy is None and await self._open():
            self._changed()
        if self._copy is None and await asyncio.to_thread(_is_taken, self._path):
            return CopyStatus(CopyState.WRONG_PATH)
        status = await _in_daemon_thread(self._download.check)
        if status.state is not CopyState.DOWNLOADING:
            return status
        if self._copy is None:
            await self._report(status)
        elif self._download.published - _made(self._copy) < _WORTH_REPLACING:
            return status
        while (status := await _in_daemon_thread(self._download.fetch)) is not None:
            if status.state is not CopyState.DOWNLOADING:
                return status
            if self._copy is None:
                await self._report(status)
        if await self._open():
            self._changed()
        return CopyStatus(CopyState.UNAVAILABLE)

    async def _open(self) -> bool:
        mirror = await asyncio.to_thread(open_mirror, self._path)
        if mirror is None:
            return False
        logger.info("Matching against the local MusicBrainz copy of %s", mirror.version)
        former = self._copy
        self._copy = LocalCatalogue(mirror, WebCatalogue(), self._backoff, self._lose)
        self._plugin.use_catalogue(self._copy)
        if former is not None:
            former.close()
        self._lost.clear()
        # Any cooldown was the web service's.
        self._backoff.record_success(type(self._plugin).__name__)
        await self._report(CopyStatus(CopyState.IN_USE, version=mirror.version))
        return True

    def _lose(self, error: Exception) -> None:
        logger.error("The local MusicBrainz copy cannot be read: %s", error)
        self._plugin.use_catalogue(WebCatalogue())
        self._backoff.record_success(WEB_SERVICE)
        self._copy.close()
        self._copy = None
        self._lost.set()
        self._changed()
        if is_damage(error):
            try:
                self._path.unlink(missing_ok=True)
            except OSError as e:
                logger.error("Could not remove the damaged copy: %s", e)

    async def _report(self, status: Optional[CopyStatus]) -> None:
        try:
            await self._db_manager.set_musicbrainz_copy(status)
        except Exception as e:
            # Only the settings page reads it.
            logger.warning("Could not record the MusicBrainz copy's state: %s", e)


def _is_taken(path: Path) -> bool:
    """Whether ``path`` is something a download must not replace."""
    return path.exists() and not holds_copy(path)


def _made(copy: LocalCatalogue) -> date:
    try:
        return date.fromisoformat(copy.version)
    except ValueError:
        return date.min


async def _in_daemon_thread(call: Callable[[], _T]) -> _T:
    """Like ``asyncio.to_thread``, whose thread would hold up the process's
    exit until the part it is fetching is in."""
    done: concurrent.futures.Future = concurrent.futures.Future()
    done.set_running_or_notify_cancel()

    def run() -> None:
        try:
            done.set_result(call())
        except Exception as e:
            done.set_exception(e)

    threading.Thread(target=run, name="musicbrainz-copy", daemon=True).start()
    return await asyncio.wrap_future(done)
