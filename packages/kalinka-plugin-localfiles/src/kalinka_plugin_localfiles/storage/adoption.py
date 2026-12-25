"""Convert one authenticated mount selection into a native library source."""

from __future__ import annotations

import asyncio
from typing import Any, Iterable, Optional

from pydantic import Field

from kalinka_plugin_sdk.storage import LocationStatus, SourcesChange, StorageLocation

from ..config_model import AccountSignIn, GuestSignIn, SmbLocation, SmbSource
from .locator import is_within, parse
from .sources import credentials_for, share_url, source_location


def folder_status(path: str, roots: Iterable[str], empty: bool) -> LocationStatus:
    paths = tuple(roots)
    return LocationStatus(
        holds=any(is_within(path, root) for root in paths),
        library_empty=empty,
        removable=path in paths,
    )


def _readable(source: SmbSource) -> bool:
    from .smb import SmbStorage

    storage = SmbStorage(credentials_for(source))
    try:
        with storage.open_directory(source_location(source)):
            return True
    finally:
        storage.close()


class _SmbChange(SourcesChange):
    """The account must remain private in diagnostics until the encrypted save."""

    add: dict[str, Any] = Field(repr=False)


class SmbFolder:
    """A native share path and its relationship to existing library sources."""

    def __init__(
        self,
        host: str,
        port: int,
        path: str,
        sources: Iterable[SmbSource],
        empty: bool,
    ):
        self._location = SmbLocation(host=host, port=port, path=path)
        target = parse(share_url(self._location))
        if target.path.lstrip("/") != path:
            raise ValueError("The share path cannot be represented exactly")
        self._target = str(target)
        self._roots = {source_location(record): record.id for record in sources}
        self._empty = empty

    async def location_status(self, location: StorageLocation) -> LocationStatus:
        return folder_status(self._target, self._roots, self._empty)

    async def adopt_smb(self, username: str, password: str) -> Optional[SourcesChange]:
        """Confirm direct access before proposing the source for encrypted storage."""
        source = SmbSource(
            location=self._location,
            authentication=AccountSignIn(username=username, password=password) if username else GuestSignIn(),
        )
        # CIFS and the native client negotiate access independently.
        try:
            if not await asyncio.to_thread(_readable, source):
                return None
        except Exception:
            return None
        return _SmbChange(
            collection="music_sources",
            add=source.model_dump(mode="json", exclude={"id"}),
        )

    async def release_location(self, location: StorageLocation) -> Optional[SourcesChange]:
        found = self._roots.get(self._target)
        return SourcesChange(collection="music_sources", remove=found) if found is not None else None
