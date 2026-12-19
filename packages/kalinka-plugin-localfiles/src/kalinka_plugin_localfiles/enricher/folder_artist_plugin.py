"""An artist's picture from the library itself: ``artist.jpg`` in the artist's
folder or beside one of its albums, where Kodi and Jellyfin look for it.

A picture the listener put there is the one they want, so it is read before
any online source and kept under its own name, which tells those sources not
to replace it. The indexer records where such pictures are (see
:mod:`..utils.artist_pictures`), and reopens an artist when one of its
appears, changes or goes; the picture is read again then, and one that is
gone gives way to the online sources.
"""

import asyncio
import logging
import os
from pathlib import Path
from typing import Dict, List, Optional

from ..config_model import LocalFilesConfig
from ..input_module_db import fold_for_match
from ..storage import build_resolver
from ..utils.artwork_store import ArtworkSave, store_artwork_from_file
from ..utils.name_utils import album_folder_for_path
from .enricher_plugin import EnricherPlugin, TransientEnrichmentError

logger = logging.getLogger(__name__.split(".")[-1])

#: Appended to an artist's id to name a picture read from its folder.
FOLDER_IMAGE_SUFFIX = "-folder"

_MAX_BYTES = 20 * 1024 * 1024


def is_folder_image(image_url: Optional[str]) -> bool:
    """Whether an artist's ``image_url`` names a picture from its folder."""
    return bool(image_url) and image_url.removesuffix(".jpg").endswith(
        FOLDER_IMAGE_SUFFIX
    )


def named_for(folder: str, name: str) -> bool:
    """Whether a folder's name contains the artist's name as whole words:
    "ABBA - Discography" is ABBA's, "Hair Metal" is not Air's."""
    wanted = fold_for_match(name)
    return bool(wanted) and f" {wanted} " in f" {fold_for_match(os.path.basename(folder))} "


class FolderArtistImagePlugin(EnricherPlugin):
    """Reads the ``artist.*`` picture recorded for an artist's folders."""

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
        """The artist's folder picture; or, when it had one and the folder no
        longer does, no picture, so another source can fill it.

        @throws TransientEnrichmentError When the picture's storage cannot be
            read: an online picture must not take the place of one the
            listener keeps on a sleeping NAS.
        """
        key = f"{artist['id']}{FOLDER_IMAGE_SUFFIX}"
        paths = await self.db_manager.get_artist_album_paths(artist["id"])
        folders = self._folders(artist.get("name") or "", paths)
        pictures = await self.db_manager.get_artist_pictures(folders)
        for folder in folders:
            path = pictures.get(folder)
            if path is None:
                continue
            outcome = await asyncio.to_thread(self._store, path, key)
            if outcome is ArtworkSave.SAVED:
                logger.debug(
                    "Artist picture for %s read from %s", artist.get("name"), path
                )
                return {"updates": {"image_url": key}}
            if outcome is None:
                await self.db_manager.forget_artist_picture(folder)
            elif outcome is ArtworkSave.IO_FAILED:
                raise TransientEnrichmentError(f"{path} could not be read")
        if is_folder_image(artist.get("image_url")):
            return {"updates": {"image_url": None}}
        return None

    async def enrich_album(self, album: Dict) -> Optional[Dict]:
        return None

    async def enrich_track(self, track: Dict) -> Optional[Dict]:
        return None

    @staticmethod
    def _folders(name: str, paths: List[str]) -> List[str]:
        """Where the artist's picture may be, most telling first: the parents
        of its album folders that are named for it, then the album folders.
        A parent named otherwise is a genre or a letter of the alphabet, and
        its picture is not this artist's."""
        albums = [
            folder
            for folder in dict.fromkeys(album_folder_for_path(p) for p in paths)
            if folder
        ]
        parents = [
            parent
            for parent in dict.fromkeys(os.path.dirname(f) for f in albums)
            if parent and named_for(parent, name)
        ]
        return list(dict.fromkeys(parents + albums))

    def _store(self, path: str, key: str) -> Optional[ArtworkSave]:
        """Store the picture at ``path``, decoded at reduced scale where the
        format allows; None when it is no longer there.

        A photo kept beside the music can be far larger than anything stored.
        """
        storage = self.storage.for_path(path)
        try:
            if storage.stat(path).size > _MAX_BYTES:
                logger.info("Skipping artist picture %s: larger than 20 MB", path)
                return ArtworkSave.UNDECODABLE
            with storage.open(path) as source:
                return store_artwork_from_file(
                    self.artwork_path, source, key, "artist", origin=path
                )
        except FileNotFoundError:
            return None
        except OSError as e:
            logger.debug("Could not read artist picture %s: %s", path, e)
            return ArtworkSave.IO_FAILED
