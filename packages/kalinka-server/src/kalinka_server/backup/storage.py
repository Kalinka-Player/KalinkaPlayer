"""Local snapshot and recoverable replacement of a closed Core installation."""

from __future__ import annotations

import fcntl
import io
import itertools
import json
import os
import shutil
import sqlite3
import stat
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from ..config_model import ServerConfig
from ..config_overrides import encode_settings, read_settings
from ..device_secrets import ENVELOPE, sync_directory, unseal
from .archive import BackupError, CACHES, LIMITS, Manifest, Reader, write, artwork_size

_CONFIG = "kalinka_conf.cfg"
_TABLES = {
    "collections.db": {"collections", "entries", "entry_genres"},
    "localfiles.db": {"tracks", "albums", "artists"},
    "dsp-profiles.db": {"profile"},
}
_SIDECARS = ("-wal", "-shm", "-journal")
_STAGE = ".kalinka-restore"
# What Core worked out about the library, which describes no other one.
_DERIVED = ("server/ai_suggestions.json",)


class DamagedData(BackupError):
    """A current data file is corrupt. Recovery needs explicit consent without undo."""


class CustomLocation(BackupError):
    """My Library keeps its database or artwork where Full recovery cannot follow."""


def _regular(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise BackupError("Expected a regular file in the Kalinka installation.")
    return True


def _connect(path: Path) -> sqlite3.Connection:
    uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
    db = sqlite3.connect(uri, uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _validate(name: str, path: Path) -> None:
    if name in _TABLES:
        # SQLite opens a truncated file as a new, empty database.
        if not path.stat().st_size:
            raise DamagedData(f"Empty database in {name}.")
        with closing(_connect(path)) as db:
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if not _TABLES[name] <= tables:
                raise BackupError(f"Unsupported database schema in {name}.")
            if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                raise DamagedData(f"Invalid database in {name}.")
    else:
        try:
            data = json.loads(path.read_bytes())
            if not isinstance(data, dict):
                raise ValueError()
            if name == "kalinka_state.json":
                from kalinka_plugin_sdk.events import PlayQueueState

                PlayQueueState.model_validate(data)
            if name == "renderers.json" and not isinstance(data.get("renderers"), dict):
                raise ValueError()
        except (ValueError, RecursionError):
            raise DamagedData(f"Invalid data in {name}.") from None


def _snapshot(path: Path) -> None:
    if path.name in _TABLES:
        sidecars = [
            p for suffix in _SIDECARS if _regular(p := Path(str(path) + suffix))
        ]
        if any(p.stat().st_size and not p.name.endswith("-shm") for p in sidecars):
            # Checkpoint in place to avoid a second full database on the boot drive.
            with closing(
                sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True)
            ) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise BackupError("Database still open.")
    _validate(path.name, path)


def _exists(path: Path) -> bool:
    if path.name not in CACHES:
        return _regular(path)
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise BackupError("Invalid artwork cache directory.")
    except FileNotFoundError:
        return False
    return True


def _remove(path: Path) -> None:
    if (
        path.name.removesuffix(".old") in CACHES
        and path.is_dir()
        and not path.is_symlink()
    ):
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


@dataclass(frozen=True)
class Installation:
    """A Core data set. Hold exclusive() while reading, restoring or running Core."""

    root: Path

    @property
    def config(self) -> Path:
        return self.root / "etc/kalinka" / _CONFIG

    @property
    def state(self) -> Path:
        return self.root / "var/lib/kalinka"

    @property
    def cache(self) -> Path:
        return self.root / "var/cache/kalinka"

    @property
    def _directories(self) -> tuple[Path, ...]:
        return self.config.parent, self.state, self.cache

    def estimate(self) -> dict[str, int]:
        files = sum(
            self._path(n).stat().st_size for n in LIMITS if _regular(self._path(n))
        )
        count, size = artwork_size(self.cache)
        return {"files": files, "artwork": size, "images": count}

    @property
    def _journal(self) -> Path:
        return self.state / _STAGE / "pending"

    def _path(self, name: str) -> Path:
        return self.config if name == _CONFIG else self.state / name

    def _targets(self, mode: str) -> Iterator[Path]:
        if mode == "settings":
            yield self.config
            return
        if mode == "full":
            for name in CACHES:
                yield self.cache / name
        for name in LIMITS:
            path = self._path(name)
            yield path
            if name in _TABLES:
                for suffix in _SIDECARS:
                    yield Path(str(path) + suffix)

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Serialize maintenance with Core, including service restarts during a restore."""
        fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BackupError(
                    "Kalinka is running or another backup operation is active."
                ) from None
            self._recover()
            yield
        finally:
            os.close(fd)

    def create(
        self,
        output: BinaryIO,
        key: bytes,
        mode: str = "full",
        progress: Callable[[int], None] | None = None,
    ) -> Manifest:
        """Snapshot only the selected data. Never export either encryption key."""
        _regular(self.config)
        values, _ = unseal(self.config, read_settings(self.config))
        self._check_settings(values, mode)
        sources = {_CONFIG: io.BytesIO(json.dumps(values, allow_nan=False).encode())}
        with ExitStack() as stack:
            if mode == "full":
                for name, limit in LIMITS.items():
                    path = self._path(name)
                    if name == _CONFIG or not _regular(path):
                        continue
                    if path.stat().st_size > limit:
                        raise BackupError(f"{name} exceeds the backup size limit.")
                    try:
                        _snapshot(path)
                    except sqlite3.DatabaseError as exc:
                        # Locks and I/O failures must still block replacement.
                        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                        if code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                            raise
                        raise DamagedData(f"Invalid database in {name}.") from None
                    sources[name] = stack.enter_context(path.open("rb"))
            return write(
                output,
                key,
                sources,
                mode=mode,
                cache=self.cache if mode == "full" else None,
                progress=progress,
                name=values.get(
                    "base_config.server.service_name", ServerConfig().service_name
                ),
            )

    def restore(self, reader: Reader) -> None:
        """Validate the complete archive before switching any live files."""
        mode = reader.manifest.mode
        try:
            for directory in self._directories:
                if directory == self.cache:
                    if mode != "full":
                        continue
                    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
                    if directory.is_symlink():
                        raise BackupError("Unsafe cache directory.")
                (directory / _STAGE).mkdir(mode=0o700)
            self._stage(reader)
            if mode != "settings":
                self._discard_derived()
            self._commit(mode)
        finally:
            self._recover()

    def _discard_derived(self) -> None:
        """Remove what Core worked out about the library being replaced.

        Before the switch, so that however it ends, a rollback included,
        nothing is left describing a library other than the one in place.
        """
        for name in _DERIVED:
            path = self.state / name
            # Never through a link: what it leads to is not Core's to clear.
            if path.parent.is_symlink():
                continue
            try:
                path.unlink()
            except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                continue
            sync_directory(path.parent)

    def _stage(self, reader: Reader) -> None:
        config = bytearray()
        if reader.manifest.mode == "full":
            for name in CACHES:
                (self.cache / _STAGE / name).mkdir(mode=0o700)
        # Consume one file at a time, even with hundreds of thousands of covers.
        for name, chunks in itertools.groupby(
            reader.chunks(), key=lambda item: item[0]
        ):
            if name == _CONFIG:
                for _, data in chunks:
                    config.extend(data)
                continue
            art = name not in LIMITS
            path = (self.cache if art else self.state) / _STAGE / name
            if art:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _new_file(path) as out:
                for _, data in chunks:
                    out.write(data)
            if not art:
                _validate(name, path)
        if reader.manifest.mode == "full":
            for directory, _, _ in os.walk(self.cache / _STAGE, topdown=False):
                sync_directory(Path(directory))
        try:
            values = json.loads(config)
        except (ValueError, RecursionError):
            raise BackupError("Invalid backup settings.") from None
        self._check_settings(values, reader.manifest.mode)
        encrypted = encode_settings(self.config, values, create=True)
        with _new_file(self.config.parent / _STAGE / _CONFIG) as out:
            out.write(encrypted)

    def _check_settings(self, values: dict, mode: str) -> None:
        if not isinstance(values, dict) or ENVELOPE in values:
            raise BackupError("Invalid backup settings.")
        if mode == "settings":
            return
        artwork = values.get("input_modules.localfiles.artwork_path")
        if mode == "full" and not _at_default(artwork, self.cache / "artwork"):
            raise CustomLocation(
                "A custom artwork directory needs a separate migration."
            )
        database = values.get("input_modules.localfiles.db_path")
        if not _at_default(database, self._path("localfiles.db")):
            raise CustomLocation(
                "A custom Local Files database needs a separate migration."
            )

    def _sync(self) -> None:
        for directory in self._directories:
            if (directory / _STAGE).exists():
                sync_directory(directory / _STAGE)
                sync_directory(directory)

    def _commit(self, mode: str) -> None:
        present = [p.name for p in self._targets(mode) if _exists(p)]
        pending = self._journal.with_suffix(".tmp")
        with _new_file(pending) as out:
            out.write(json.dumps(dict(mode=mode, present=present)).encode())
        os.replace(pending, self._journal)
        self._sync()
        for path in self._targets(mode):
            directory = path.parent / _STAGE
            if path.name in present:
                os.replace(path, directory / (path.name + ".old"))
                sync_directory(directory)
            staged = directory / path.name
            if staged.exists():
                os.replace(staged, path)
        self._sync()
        self._journal.unlink()
        sync_directory(self._journal.parent)

    def _recover(self) -> None:
        """Undo an interrupted install before Core can open any of its databases."""
        stages = [directory / _STAGE for directory in self._directories]
        if not any(stage.exists() or stage.is_symlink() for stage in stages):
            return
        targets = {path.name for path in self._targets("full")}
        allowed = (
            targets | {name + ".old" for name in targets} | {"pending", "pending.tmp"}
        )
        for stage in stages:
            if stage.is_symlink() or stage.parent.is_symlink():
                raise BackupError("Unsafe restore directory.")
            if not stage.exists():
                continue
            for entry in stage.iterdir():
                if stage.parent == self.cache:
                    cache_name = entry.name.removesuffix(".old")
                    if cache_name not in CACHES or not stat.S_ISDIR(
                        entry.lstat().st_mode
                    ):
                        raise BackupError("Unsafe artwork restore directory.")
                elif entry.name not in allowed or not _regular(entry):
                    raise BackupError("Unsafe restore directory.")
        if _regular(self._journal):
            journal = json.loads(self._journal.read_bytes())
            if isinstance(journal, list):
                journal = {"mode": "legacy", "present": journal}
            if not isinstance(journal, dict) or journal.get("mode") not in (
                "full",
                "settings",
                "legacy",
            ):
                raise BackupError("Damaged recovery journal.")
            mode, present = journal["mode"], journal.get("present")
            if not isinstance(present, list) or any(
                not isinstance(n, str) or n not in targets for n in present
            ):
                raise BackupError(
                    "Damaged recovery journal. Keep the original storage."
                )
            for path in self._targets(mode):
                old = path.parent / _STAGE / (path.name + ".old")
                if path.name not in present:
                    _remove(path)
                elif old.exists():
                    if path.name in CACHES:
                        _remove(path)
                    os.replace(old, path)
            self._sync()
            self._journal.unlink()
            sync_directory(self._journal.parent)
        for stage in stages:
            if stage.exists():
                for entry in stage.iterdir():
                    _remove(entry)
                stage.rmdir()


def _at_default(value: object, default: Path) -> bool:
    return value is None or (
        isinstance(value, str) and os.path.normpath(value) == os.path.normpath(default)
    )


@contextmanager
def _new_file(path: Path) -> Iterator[BinaryIO]:
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
    ) as out:
        yield out
        out.flush()
        os.fsync(out.fileno())
