"""The ``artist.jpg`` a listener keeps in an artist's folder, where Kodi and
Jellyfin look for it.

The indexer records where they are as it walks the library, so the enricher
never lists a folder itself and a change to one reopens the artists it is
for.
"""

import os
from typing import Optional, Sequence

_STEM = "artist"
#: In order of preference when a folder holds more than one.
_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


def is_artist_picture_name(name: str) -> bool:
    stem, ext = os.path.splitext(name)
    return stem.lower() == _STEM and ext.lower() in _EXTENSIONS


def artist_picture_in(entries: Sequence) -> Optional[object]:
    """The artist picture among a folder's listed entries, if any."""
    found = {}
    for entry in entries:
        if not entry.is_dir and is_artist_picture_name(entry.name):
            found.setdefault(os.path.splitext(entry.name)[1].lower(), entry)
    return next((found[ext] for ext in _EXTENSIONS if ext in found), None)


def folder_range(folder: str):
    """Every path under ``folder`` as a ``(lo, hi)`` range: they sort after
    ``folder/`` and before ``folder0``, ``0`` following ``/``."""
    prefix = folder if folder.endswith("/") else folder + "/"
    return prefix, prefix[:-1] + "0"
