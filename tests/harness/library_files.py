"""Music files as a library someone has holds them: tagged as album tracks,
and written long ago."""

from __future__ import annotations

import os
import time
from pathlib import Path

from mutagen.flac import FLAC

# The indexer holds a file written moments ago until it has stopped changing.
_WRITTEN_AGO_S = 7200


def tag_as_settled(path: Path, *, artist: str, album: str, title: str, number: int) -> None:
    """Tag the FLAC file at ``path`` as track ``number`` of ``album``, and set
    its mtime back so the indexer takes it as it is."""
    tags = FLAC(path)
    tags["artist"] = artist
    tags["albumartist"] = artist
    tags["album"] = album
    tags["title"] = title
    tags["tracknumber"] = str(number)
    tags.save()
    written_at = time.time() - _WRITTEN_AGO_S
    os.utime(path, (written_at, written_at))
