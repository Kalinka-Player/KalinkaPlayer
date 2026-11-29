"""Artwork files on disk, in the three sizes every consumer expects.

One writer for the downloaded-cover layout (``<artwork>/<type>/<id>_<size>.jpg``)
shared by the indexer's embedded-art extraction and every enrichment source
that fetches covers, so the sizes and naming cannot drift apart.

Two ways in, because callers hold covers in two forms: a source that fetched
one over HTTP has bytes, while a sleeve scan found beside the audio is a file
— and reading that as it decodes lets a large one be decoded without first
being held in memory whole.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import threading
import time
import weakref
from enum import Enum, auto
from pathlib import Path
from typing import BinaryIO, Optional, Tuple, Union

from kalinka_plugin_sdk.datamodel import CoverImage
from PIL import Image

from .watched_file import WatchedFile

logger = logging.getLogger(__name__.split(".")[-1])

_SIZES = (("thumbnail", 50), ("small", 230), ("large", 600))
_LARGEST = max(size for _, size in _SIZES)
_SIZE_FILES = {f"{name}.jpg" for name, _ in _SIZES}


_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def artwork_lock(entity_id: str) -> asyncio.Lock:
    """Held while an entity's cover is decided and written: the indexer and
    the enrichers share one event loop and these files."""
    lock = _LOCKS.get(entity_id)
    if lock is None:
        lock = _LOCKS[entity_id] = asyncio.Lock()
    return lock


def artwork_file(
    artwork_path: Union[str, os.PathLike], entity_type: str, image_id: str, size: str
) -> Path:
    """Where one size of a stored image set is."""
    return Path(artwork_path) / entity_type / f"{image_id}_{size}.jpg"


def served_cover(
    entity_type: str, image_id: str, version: Optional[int] = None
) -> CoverImage:
    """The URLs the server answers a stored image set at, through the
    module's ``get_resource_path``.

    @param version When the set was written. A cover replaced in place
        keeps its name, so clients that cache by URL learn of the new one
        only from this.
    """
    base = f"/resource/{entity_type}/{image_id}"
    query = "" if version is None else f"?v={_base36(version)}"
    return CoverImage(
        thumbnail=f"{base}_thumbnail.jpg{query}",
        small=f"{base}_small.jpg{query}",
        large=f"{base}_large.jpg{query}",
    )


def _base36(number: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    text = ""
    while True:
        number, digit = divmod(number, 36)
        text = digits[digit] + text
        if not number:
            return text


#: Spares a source that has stored a cover but not yet recorded it.
_SWEEP_GRACE_S = 3600


def sweep_artwork(
    artwork_path: Union[str, os.PathLike], entity_type: str, keep: set
) -> int:
    """Delete stored image sets of ``entity_type`` whose key is not in
    ``keep``, and leftovers of interrupted writes, and say how many files
    went."""
    directory = Path(artwork_path) / entity_type
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    cutoff = time.time() - _SWEEP_GRACE_S
    removed = 0
    for entry in entries:
        key, _, size = entry.name.rpartition("_")
        wanted = size in _SIZE_FILES and key in keep
        try:
            if wanted or entry.stat().st_mtime > cutoff:
                continue
            os.unlink(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


def dhash_image(img: Image.Image) -> str:
    """64-bit row-difference hash (dHash) of a picture, as 16 hex digits.

    Adjacent-pixel brightness on a 9x8 grayscale downscale: the same cover
    re-encoded or resized lands within a few bits, which is what lets an
    embedded thumbnail be matched against a sleeve scan.
    """
    px = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS).tobytes()
    bits = 0
    for row in range(8):
        for col in range(8):
            left = px[row * 9 + col]
            right = px[row * 9 + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return f"{bits:016x}"


_DIGESTED_END = 8 * 1024


def picture_digest(image_data: bytes) -> str:
    """Names an encoded picture without decoding it, by its length and its
    first and last 8 KiB: two pictures that differ differ there, in the
    headers or in the last of the compressed data, and a scan of a sleeve
    can run to megabytes. Files carrying the same picture share it, so it
    is decoded once for all."""
    digest = hashlib.blake2b(len(image_data).to_bytes(8, "little"), digest_size=16)
    if len(image_data) <= 2 * _DIGESTED_END:
        digest.update(image_data)
    else:
        digest.update(image_data[:_DIGESTED_END])
        digest.update(image_data[-_DIGESTED_END:])
    return digest.hexdigest()


def image_workers() -> int:
    """How many pictures to decode at once: one per core this process may
    run on. PIL lets go of the interpreter while it decodes and resizes."""
    affinity = getattr(os, "sched_getaffinity", None)
    return max(1, len(affinity(0)) if affinity else os.cpu_count() or 1)


def dhash_bytes(image_data: bytes) -> Optional[str]:
    """:func:`dhash_image` of an encoded picture, or None when it will not
    decode."""
    try:
        with Image.open(io.BytesIO(image_data)) as img:
            return dhash_image(img)
    except Exception as e:  # noqa: BLE001 - a broken picture has no hash
        logger.debug("art phash failed: %s", e)
        return None


class ArtworkSave(Enum):
    """How storing a cover went, for a caller that remembers failures."""

    SAVED = auto()
    #: The picture itself is broken: the same bytes will fail the same way.
    UNDECODABLE = auto()
    #: The source could not be read or the artwork could not be written,
    #: which says nothing about the picture.
    IO_FAILED = auto()


def save_artwork_images(
    artwork_path: Union[str, os.PathLike],
    image_data: bytes,
    entity_id: str,
    entity_type: str,
    origin: Optional[str] = None,
) -> bool:
    """Decode ``image_data`` and save it as thumbnail/small/large JPEGs.

    Returns False (and logs) on any failure — a broken image must not fail
    the enrichment or indexing pass that found it.

    @param origin Where the image came from, named in the failure log so
        the broken file can be found; only the entity is named without it.
    """
    outcome = store_artwork_images(
        artwork_path, image_data, entity_id, entity_type, origin
    )
    return outcome is ArtworkSave.SAVED


def store_artwork_images(
    artwork_path: Union[str, os.PathLike],
    image_data: bytes,
    entity_id: str,
    entity_type: str,
    origin: Optional[str] = None,
) -> ArtworkSave:
    """As :func:`save_artwork_images`, saying why nothing was saved."""
    try:
        with Image.open(io.BytesIO(image_data)) as img:
            decoded = _decoded(img, None)
            return store_decoded_image(
                decoded, artwork_path, entity_id, entity_type, origin
            )
    except Exception as e:  # noqa: BLE001 - reported as the outcome
        _log_failure(entity_type, entity_id, origin, e)
        return ArtworkSave.UNDECODABLE


def store_artwork_from_file(
    artwork_path: Union[str, os.PathLike],
    source: BinaryIO,
    entity_id: str,
    entity_type: str,
    box: Optional[Tuple[float, float, float, float]] = None,
    origin: Optional[str] = None,
) -> ArtworkSave:
    """As :func:`store_artwork_images`, for a cover that is already a file.

    @param source The image as an open binary file — which is how a cover on
        a share arrives, since only its storage can read it. A read that
        fails part-way is told apart from a picture that will not decode.

    A sleeve scan can be far larger than anything downloaded, so the JPEG
    decoder is asked for a reduced scale up front: nothing here needs more
    than the largest stored size, and a 3000px scan then costs a sixteenth
    of the memory. ``draft`` is a no-op for formats that cannot do it.

    @param box The part of the image to keep, as ``(left, top, right,
        bottom)`` fractions — the whole image when omitted. Fractions
        because ``draft`` has already changed what the pixels measure.
    @param origin As for :func:`save_artwork_images`; an open file cannot
        say where it came from.
    """
    watched = WatchedFile(source)
    try:
        with Image.open(watched) as img:
            img.draft("RGB", (_LARGEST, _LARGEST))
            decoded = _decoded(img, box)
            return store_decoded_image(
                decoded, artwork_path, entity_id, entity_type, origin
            )
    except Exception as e:  # noqa: BLE001 - reported as the outcome
        _log_failure(entity_type, entity_id, origin, e)
        if watched.read_error is not None:
            return ArtworkSave.IO_FAILED
        return ArtworkSave.UNDECODABLE


def _log_failure(
    entity_type: str, entity_id: str, origin: Optional[str], error: Exception
) -> None:
    source = f" from {origin}" if origin else ""
    logger.error(
        f"Error saving artwork for {entity_type} {entity_id}{source}: {error}"
    )


def _decoded(
    img: Image.Image, box: Optional[Tuple[float, float, float, float]]
) -> Image.Image:
    """``img`` decoded in full, cut to ``box`` and in RGB. Raises whatever
    the picture's decoder does."""
    img.load()
    img = _cropped(img, box)
    return img if img.mode == "RGB" else img.convert("RGB")


def _cropped(
    img: Image.Image, box: Optional[Tuple[float, float, float, float]]
) -> Image.Image:
    """``img`` reduced to ``box``, or unchanged when there is nothing to cut."""
    if not box:
        return img
    width, height = img.size
    left, top, right, bottom = box
    return img.crop(
        (
            int(left * width),
            int(top * height),
            int(right * width),
            int(bottom * height),
        )
    )


def store_decoded_image(
    img: Image.Image,
    artwork_path: Union[str, os.PathLike],
    entity_id: str,
    entity_type: str,
    origin: Optional[str] = None,
) -> ArtworkSave:
    """Write one decoded RGB image out in every size. Never raises: the
    picture is already decoded, so a failure here is the artwork
    directory's.

    Each size is written beside its name and moved into place, so a reader
    never sees one half written — the server sending a cover composed a
    moment ago included.
    """
    try:
        dir_path = os.path.join(artwork_path, entity_type)
        os.makedirs(dir_path, exist_ok=True)
        for suffix, size in _SIZES:
            copy = img.copy()
            copy.thumbnail((size, size), Image.Resampling.LANCZOS)
            _write_jpeg(copy, os.path.join(dir_path, f"{entity_id}_{suffix}.jpg"))
    except Exception as e:  # noqa: BLE001 - reported as the outcome
        _log_failure(entity_type, entity_id, origin, e)
        return ArtworkSave.IO_FAILED
    return ArtworkSave.SAVED


def _write_jpeg(img: Image.Image, target: str) -> None:
    partial = f"{target}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        img.save(partial, "JPEG", quality=90)
        os.replace(partial, target)
    except BaseException:
        if os.path.exists(partial):
            os.unlink(partial)
        raise
