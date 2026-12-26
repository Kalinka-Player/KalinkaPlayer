"""Getting the local copy of MusicBrainz onto this device.

It is published in parts, each compressed by itself: an interrupted download
goes on with the part it was at, and the disk never holds the whole copy both
packed and unpacked.
"""

from __future__ import annotations

import glob
import hashlib
import logging
import os
import shutil
import time
from datetime import date
from pathlib import Path
from typing import List, Optional

import zstandard
from kalinka_plugin_sdk.downloads import download_file
from pydantic import AnyHttpUrl, BaseModel, Field, ValidationError, model_validator

from .mb_copy_state import CopyState, CopyStatus
from .mb_snapshot import SNAPSHOT_FORMAT

logger = logging.getLogger(__name__.split(".")[-1])

MANIFEST_URL = (
    "https://github.com/Kalinka-Player/musicbrainz-snapshot/releases/latest/"
    f"download/manifest-v{SNAPSHOT_FORMAT}.json"
)

_MANIFEST_MAX_BYTES = 1 << 20
_CHUNK = 1 << 20


class _Part(BaseModel):
    url: AnyHttpUrl
    #: Unpacked.
    size: int = Field(gt=0)
    #: Of the packed file.
    sha256: str


class _Manifest(BaseModel):
    format: int
    version: date
    size: int = Field(gt=0)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    parts: List[_Part]

    @model_validator(mode="after")
    def _parts_make_the_copy(self) -> "_Manifest":
        if sum(part.size for part in self.parts) != self.size:
            raise ValueError("the parts do not add up to the copy")
        return self


class CopyDownload:
    """Downloads the copy published at ``url`` to ``path``, always leaving
    ``reserve`` bytes free there. Every call blocks.

    What has arrived is kept beside ``path`` between calls and restarts, and
    replaces it only once whole and matching its digest.
    """

    def __init__(self, path: Path, reserve: int, url: str) -> None:
        self._path = path
        self._reserve = reserve
        self._url = url
        self._manifest: Optional[_Manifest] = None
        # Not fetched again: its parts were as announced, and the sum was not.
        self._refused = ""
        self._since = 0.0
        self._fetched = 0

    def check(self) -> CopyStatus:
        """Whether there is a copy to get and room for it: ``DOWNLOADING``
        when :meth:`fetch` may go ahead."""
        self._manifest = self._read_manifest()
        if self._manifest is None:
            return CopyStatus(CopyState.UNAVAILABLE)
        self.discard(but=self._partial)
        self._since = time.monotonic()
        self._fetched = 0
        return self._no_room() or self._progress()

    @property
    def published(self) -> date:
        """The day the copy :meth:`check` found was made."""
        return self._manifest.version

    def fetch(self) -> Optional[CopyStatus]:
        """Get the next part still missing or, once all are here, put the copy
        in place. None when it is; ``DOWNLOADING``, with how far it is, when
        another call has more to do; else what kept it."""
        start = 0
        for part in self._manifest.parts:
            end = start + part.size
            if self.received() < end:
                no_room = self._no_room()
                if no_room:
                    return no_room
                if not self._append(part, start):
                    return CopyStatus(CopyState.UNAVAILABLE)
                self._fetched += part.size
                progress = self._progress()
                logger.info("Local MusicBrainz copy: %s", progress.progress)
                return progress
            start = end
        with open(self._partial, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        if digest != self._manifest.sha256:
            logger.error("Discarded the local MusicBrainz copy: SHA-256 %s", digest)
            self.discard()
            self._refused = self._manifest.sha256
            return CopyStatus(CopyState.UNAVAILABLE)
        os.replace(self._partial, self._path)
        return None

    def received(self) -> int:
        """How much of the copy :meth:`check` found is here already."""
        try:
            return self._partial.stat().st_size if self._manifest else 0
        except FileNotFoundError:
            return 0

    def discard(self, but: Optional[Path] = None) -> None:
        """Delete what has arrived of any copy, except ``but``."""
        if not self._path.name:
            return
        for purpose in ("*.partial", "packed*", "manifest*"):
            pattern = f"{glob.escape(self._path.name)}.{purpose}"
            for leftover in self._path.parent.glob(pattern):
                if leftover != but:
                    leftover.unlink(missing_ok=True)

    def _read_manifest(self) -> Optional[_Manifest]:
        if not self._path.parent.is_dir():
            logger.warning("There is no %s for the local copy", self._path.parent)
            return None
        landing = self._beside("manifest")
        if not download_file(self._url, str(landing), max_bytes=_MANIFEST_MAX_BYTES):
            return None
        try:
            manifest = _Manifest.model_validate_json(landing.read_bytes())
        except ValidationError as e:
            logger.error("The MusicBrainz copy's manifest is not valid: %s", e)
            return None
        finally:
            landing.unlink()
        if manifest.format != SNAPSHOT_FORMAT:
            logger.error("Cannot read MusicBrainz copies of format %d", manifest.format)
            return None
        return None if manifest.sha256 == self._refused else manifest

    def _append(self, part: _Part, start: int) -> bool:
        packed = self._beside("packed")
        try:
            if not download_file(str(part.url), str(packed), max_bytes=2 * part.size):
                return False
            with open(packed, "rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
                if digest != part.sha256:
                    raise ValueError(f"SHA-256 {digest}, expected {part.sha256}")
                f.seek(0)
                self._unpack(f, part.size, start)
            return True
        except (OSError, ValueError, zstandard.ZstdError) as e:
            logger.error("Discarded %s: %s", part.url, e)
            return False
        finally:
            packed.unlink(missing_ok=True)

    def _unpack(self, packed, size: int, start: int) -> None:
        with open(self._partial, "ab") as out:
            out.truncate(start)
            left = size
            reader = zstandard.ZstdDecompressor().stream_reader(packed)
            while chunk := reader.read(_CHUNK):
                left -= len(chunk)
                if left < 0:
                    raise ValueError(f"unpacks to more than {size} bytes")
                out.write(chunk)
            if left:
                raise ValueError(f"unpacks to {size - left} of {size} bytes")
            out.flush()
            os.fsync(out.fileno())

    def _beside(self, purpose: str) -> Path:
        return self._path.with_name(f"{self._path.name}.{purpose}")

    @property
    def _partial(self) -> Path:
        """Named by the digest, so another publication starts afresh."""
        return self._beside(f"{self._manifest.sha256[:12]}.partial")

    def _progress(self) -> CopyStatus:
        size, received = self._manifest.size, self.received()
        pace = (time.monotonic() - self._since) / self._fetched if self._fetched else 0
        return CopyStatus(
            CopyState.DOWNLOADING,
            size=size,
            received=received,
            left_s=round((size - received) * pace),
        )

    def _no_room(self) -> Optional[CopyStatus]:
        """The status without room for the rest. What had arrived is given
        up then: the disk is wanted for something else."""
        largest = max((part.size for part in self._manifest.parts), default=0)
        beside = largest + self._reserve
        missing = self._manifest.size - self.received()
        if shutil.disk_usage(self._path.parent).free >= missing + beside:
            return None
        self.discard()
        return CopyStatus(CopyState.NO_ROOM, size=self._manifest.size + beside)
