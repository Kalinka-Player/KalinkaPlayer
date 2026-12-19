"""An artist's picture from the library itself: ``artist.jpg`` in the artist's
folder or beside one of its albums, where Kodi and Jellyfin look for it.

A picture the listener put there is the one they want, so it is read before
any online source and kept under its own name, which tells those sources not
to replace it.
"""

import asyncio
import logging
import os
from pathlib import Path
from typing import Dict, List, Optional

from ..config_model import LocalFilesConfig
from ..input_module_db import fold_for_match
from ..storage import build_resolver, library_roots
from ..utils.artwork_store import ArtworkSave, store_artwork_from_file
from ..utils.name_utils import album_folder_for_path
from .enricher_plugin import EnricherPlugin

logger = logging.getLogger(__name__.split(".")[-1])

#: Appended to an artist's id to name a picture read from its folder.
FOLDER_IMAGE_SUFFIX = "-folder"

_STEM = "artist"
_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_MAX_BYTES = 20 * 1024 * 1024
#: Album folders looked in per artist: a large discography sits under one
#: artist folder, so the first few already reach it.
_MAX_ALBUM_FOLDERS = 12


def is_folder_image(image_url: Optional[str]) -> bool:
    """Whether an artist's ``image_url`` names a picture from its folder."""
    return bool(image_url) and image_url.removesuffix(".jpg").endswith(
        FOLDER_IMAGE_SUFFIX
    )


class FolderArtistImagePlugin(EnricherPlugin):
    """Reads ``artist.jpg`` from the folders an artist's albums are in."""

    ENRICHER_VERSION = 1

    def __init__(self, config: LocalFilesConfig, db_manager, storage=None):
        self.config = config
        self.db_manager = db_manager
        self.artwork_path = Path(config.artwork_path).expanduser().resolve()
        self.storage = storage or build_resolver(config)

    def can_enrich_artist(self) -> bool:
        return True

    def can_enrich_album(self) -> bool:
        return False

    def can_enrich_track(self) -> bool:
        return False

    async def enrich_artist(self, artist: Dict) -> Optional[Dict]:
        paths = await self.db_manager.get_artist_album_paths(artist["id"])
        if not paths:
            return None
        key = f"{artist['id']}{FOLDER_IMAGE_SUFFIX}"
        origin = await asyncio.to_thread(
            self._store_first, artist.get("name") or "", paths, key
        )
        if origin is None:
            return None
        logger.debug("Artist picture for %s read from %s", artist.get("name"), origin)
        return {"updates": {"image_url": key}}

    async def enrich_album(self, album: Dict) -> Optional[Dict]:
        return None

    async def enrich_track(self, track: Dict) -> Optional[Dict]:
        return None

    def _store_first(self, name: str, paths: List[str], key: str) -> Optional[str]:
        """Store the first ``artist.*`` picture in the artist's folders that
        decodes, under ``key``; returns where it was. An album's parent
        counts as the artist's folder only when it is named for the artist:
        elsewhere it is a genre or a letter of the alphabet, and its picture
        is not this artist's."""
        roots = library_roots(self.config, self.storage)
        albums = [
            folder
            for folder in dict.fromkeys(album_folder_for_path(p) for p in paths)
            if folder and self.storage.root_of(folder, roots) is not None
        ][:_MAX_ALBUM_FOLDERS]
        wanted = fold_for_match(name)
        parents = []
        for folder in albums:
            parent = os.path.dirname(folder)
            if (
                wanted
                and parent != folder
                and self.storage.root_of(parent, roots) is not None
                and wanted in fold_for_match(os.path.basename(parent))
            ):
                parents.append(parent)
        for folder in dict.fromkeys(parents + albums):
            picture = self._picture_in(folder)
            if picture is not None and self._store(picture, key):
                return picture
        return None

    def _picture_in(self, folder: str) -> Optional[str]:
        try:
            entries = self.storage.for_path(folder).listdir(folder)
        except Exception as e:
            logger.debug("Could not list %s for an artist picture: %s", folder, e)
            return None
        found = {}
        for entry in entries:
            stem, ext = os.path.splitext(entry.name)
            if not entry.is_dir and stem.lower() == _STEM and ext.lower() in _EXTENSIONS:
                found.setdefault(ext.lower(), entry)
        entry = next((found[ext] for ext in _EXTENSIONS if ext in found), None)
        if entry is None:
            return None
        if self.storage.for_path(entry.path).size_of(entry) > _MAX_BYTES:
            logger.info("Skipping artist picture %s: larger than 20 MB", entry.path)
            return None
        return entry.path

    def _store(self, path: str, key: str) -> bool:
        """Decoded at reduced scale where the format allows: a photo kept
        beside the music can be far larger than anything stored."""
        try:
            with self.storage.for_path(path).open(path) as source:
                saved = store_artwork_from_file(
                    self.artwork_path, source, key, "artist", origin=path
                )
        except Exception as e:
            logger.debug("Could not read artist picture %s: %s", path, e)
            return False
        return saved is ArtworkSave.SAVED
