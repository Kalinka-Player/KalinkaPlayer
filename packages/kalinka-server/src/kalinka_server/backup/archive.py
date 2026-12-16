"""Encrypted backup records. V2 adds fast compression, backup scope and streamed covers."""

from __future__ import annotations

import json
import os
import stat
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..version import get_version

_MAGIC = b"KALINKA\x00"
_CHUNK = 1024 * 1024
_MAX_MANIFEST = 8192
_TAG = 16
MAX_SETTINGS = 16 * _CHUNK
MAX_TOTAL = 16 * 1024 * _CHUNK
MAX_IMAGES = 1_000_000
CACHES = ("artwork", "catalog_art", "drives-art")
LIMITS = {
    "kalinka_conf.cfg": MAX_SETTINGS,
    "kalinka_state.json": 128 * _CHUNK,
    "renderers.json": 16 * _CHUNK,
    "collections.db": MAX_TOTAL,
    "dsp-profiles.db": MAX_TOTAL,
    "localfiles.db": MAX_TOTAL,
}


class BackupError(Exception):
    """An error safe to display without exposing backup contents."""


def artwork_name(name: str) -> bool:
    parts = name.split("/")
    return (
        2 <= len(parts) <= 4
        and parts[0] in CACHES
        and all(
            part not in ("", ".", "..")
            and len(part) <= 255
            and "\\" not in part
            and "\x00" not in part
            for part in parts
        )
        and (
            name.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
            or name == "catalog_art/index.json"
        )
    )


def artwork_files(cache: Path) -> Iterator[tuple[str, int]]:
    """Two bounded-memory walks, without following links or collecting paths in RAM."""

    def walk(directory: Path, name: str, depth: int):
        with os.scandir(directory) as entries:
            for entry in entries:
                child = f"{name}/{entry.name}"
                if entry.is_dir(follow_symlinks=False) and depth < 3:
                    yield from walk(Path(entry.path), child, depth + 1)
                elif entry.is_file(follow_symlinks=False) and artwork_name(child):
                    size = entry.stat(follow_symlinks=False).st_size
                    if size:
                        yield child, size
                elif entry.is_symlink():
                    raise BackupError("Unexpected link in artwork cache.")

    if cache.is_symlink():
        raise BackupError("Unsafe artwork cache root.")
    for name in CACHES:
        path = cache / name
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise BackupError("Invalid artwork directory.")
        yield from walk(path, name, 1)


def artwork_size(cache: Path) -> tuple[int, int]:
    count = size = 0
    for _, length in artwork_files(cache):
        count += 1
        size += length
    return count, size


@dataclass(frozen=True)
class Manifest:
    created: str
    server: str
    files: dict[str, int]
    name: str
    mode: str = "legacy"
    images: int = 0
    artwork: int = 0

    @property
    def total(self) -> int:
        return sum(self.files.values()) + self.artwork

    def __post_init__(self):
        if (
            not isinstance(self.created, str)
            or not isinstance(self.server, str)
            or not isinstance(self.name, str)
            or not isinstance(self.files, dict)
            or "kalinka_conf.cfg" not in self.files
            or any(
                type(size) is not int or not 0 < size <= LIMITS.get(name, 0)
                for name, size in self.files.items()
            )
            or self.mode not in ("settings", "full", "legacy")
            or (self.mode == "settings" and len(self.files) != 1)
            or type(self.images) is not int
            or not 0 <= self.images <= MAX_IMAGES
            or type(self.artwork) is not int
            or self.artwork < self.images
            or (self.mode != "full" and self.artwork)
            or self.total > MAX_TOTAL
        ):
            raise BackupError("Unsupported backup contents or file size.")
        if not (
            self.created.isascii()
            and self.created.isprintable()
            and self.server.isascii()
            and self.server.isprintable()
        ):
            raise BackupError("Invalid backup metadata.")


def _read(source: BinaryIO, count: int) -> bytes:
    data = source.read(count)
    if len(data) != count:
        raise BackupError("The backup or source file is incomplete.")
    return data


class _Records:
    """Every archive gets its own key and nonce prefix. Record zero is the manifest."""

    def __init__(self, key: bytes, header: bytes):
        self.header = header
        if len(key) != 32:
            raise BackupError("Invalid recovery key.")
        version = header[len(_MAGIC)]
        derived = HKDF(
            algorithm=SHA256(),
            length=32,
            salt=header[len(_MAGIC) + 1 :],
            info=f"kalinka:backup:v{version}".encode(),
        ).derive(key)
        self.aead = AESGCM(derived)
        self.count = 0

    def nonce(self) -> bytes:
        nonce = self.header[-8:] + struct.pack(">I", self.count)
        self.count += 1
        return nonce

    def send(self, output: BinaryIO, data: bytes) -> None:
        encrypted = self.aead.encrypt(self.nonce(), data, self.header)
        output.write(struct.pack(">I", len(encrypted)))
        output.write(encrypted)

    def read(self, source: BinaryIO, limit: int, *, fixed: bool = False) -> bytes:
        length = limit + _TAG if fixed else struct.unpack(">I", _read(source, 4))[0]
        if not _TAG < length <= limit + _TAG:
            raise BackupError("Invalid backup record size.")
        try:
            return self.aead.decrypt(self.nonce(), _read(source, length), self.header)
        except InvalidTag:
            raise BackupError("Wrong recovery key or damaged backup.") from None


def write(
    output: BinaryIO,
    key: bytes,
    sources: Mapping[str, BinaryIO],
    *,
    name: str = "",
    mode: str = "full",
    cache: Path | None = None,
    progress: Callable[[int], None] | None = None,
) -> Manifest:
    files = {n: f.seek(0, os.SEEK_END) for n, f in sources.items()}
    images, artwork = artwork_size(cache) if cache else (0, 0)
    manifest = Manifest(
        datetime.now(timezone.utc).isoformat(),
        get_version(),
        files,
        name,
        mode,
        images,
        artwork,
    )
    header = _MAGIC + b"\x02" + os.urandom(24)
    records = _Records(key, header)
    payload = json.dumps(vars(manifest)).encode()
    if len(payload) > _MAX_MANIFEST:
        raise BackupError("Backup metadata too large.")
    output.write(header)
    records.send(output, payload)
    done, percent = 0, -1

    def send_file(f: BinaryIO, size: int, compress: bool) -> None:
        nonlocal done, percent
        for offset in range(0, size, _CHUNK):
            data = _read(f, min(size - offset, _CHUNK))
            # Only a shorter record denotes compressed data. JPEGs are already compressed.
            packed = zlib.compress(data, level=1) if compress else data
            records.send(output, packed if len(packed) < len(data) else data)
            done += len(data)
            if progress and done * 100 // manifest.total != percent:
                percent = done * 100 // manifest.total
                progress(percent)

    for filename, size in files.items():
        f = sources[filename]
        f.seek(0)
        send_file(f, size, True)
    if cache:
        for filename, size in artwork_files(cache):
            records.send(output, json.dumps([filename, size]).encode())
            fd = os.open(cache / filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise BackupError("Invalid artwork file.")
                send_file(f, size, filename.endswith(".json"))
            images -= 1
            artwork -= size
        if images or artwork:
            raise BackupError("Artwork changed during backup.")
    return manifest


def _unpack(data: bytes, size: int) -> bytes:
    if len(data) == size:
        return data
    stream = zlib.decompressobj()
    try:
        raw = stream.decompress(data, size + 1)
    except zlib.error:
        raise BackupError("Invalid compressed backup record.") from None
    if len(raw) != size or not stream.eof or stream.unused_data:
        raise BackupError("Invalid compressed backup record.")
    return raw


class Reader:
    """Authenticate before decompression. Bound both compressed and expanded size."""

    def __init__(self, source: BinaryIO, key: bytes):
        self.source = source
        header = _read(source, len(_MAGIC) + 25)
        self.version = header[len(_MAGIC)]
        if not header.startswith(_MAGIC) or self.version not in (1, 2):
            raise BackupError("Unrecognized backup or unsupported format version.")
        self.records = _Records(key, header)
        raw = self.records.read(source, _MAX_MANIFEST)
        try:
            self.manifest = Manifest(**json.loads(raw))
            if (self.version == 1) != (self.manifest.mode == "legacy"):
                raise ValueError()
        except (ValueError, TypeError, RecursionError):
            raise BackupError("Invalid backup metadata.") from None

    def _entries(self) -> Iterator[tuple[str, int]]:
        yield from self.manifest.files.items()
        left = self.manifest.artwork
        previous = None
        for _ in range(self.manifest.images):
            raw = self.records.read(self.source, _MAX_MANIFEST)
            try:
                name, size = json.loads(raw)
                if (
                    not isinstance(name, str)
                    or not artwork_name(name)
                    or name == previous
                    or type(size) is not int
                    or not 0 < size <= left
                ):
                    raise ValueError()
            except (TypeError, ValueError, RecursionError):
                raise BackupError("Invalid artwork entry.") from None
            previous = name
            left -= size
            yield name, size
        if left:
            raise BackupError("Incomplete artwork.")

    def chunks(self) -> Iterator[tuple[str, bytes]]:
        for name, size in self._entries():
            for offset in range(0, size, _CHUNK):
                count = min(size - offset, _CHUNK)
                data = self.records.read(self.source, count, fixed=self.version == 1)
                yield name, _unpack(data, count)
        if self.source.read(1):
            raise BackupError("Unexpected trailing data in the backup.")

    def verify(self) -> Manifest:
        for _ in self.chunks():
            pass
        return self.manifest
