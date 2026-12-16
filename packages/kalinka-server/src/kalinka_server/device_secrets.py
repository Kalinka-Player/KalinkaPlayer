"""Device encryption for config overrides, independent of network authentication."""

from __future__ import annotations

import base64
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .credential_names import is_credential_name

ENVELOPE = "$kalinka"
_CONTEXT = b"kalinka:configuration:v1"


class DeviceKeyError(OSError):
    """The installation cannot safely read or update its protected settings."""


def key_path(config: Path) -> Path:
    """Keep the key outside /etc on installations, including mounted cards."""
    directory = config.absolute().parent
    if directory.parts[-2:] == ("etc", "kalinka"):
        return directory.parents[1] / "var/lib/kalinka/private/config.key"
    return directory / ".kalinka-private/config.key"


def sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _provision(key: Path) -> None:
    fd, name = tempfile.mkstemp(dir=key.parent, prefix=".key-")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(AESGCM.generate_key(bit_length=256))
            out.flush()
            os.fsync(out.fileno())
        try:
            # Never replace a key published by a concurrent first writer.
            os.link(name, key)
        except FileExistsError:
            pass
    finally:
        os.unlink(name)
    sync_directory(key.parent)
    sync_directory(key.parent.parent)


def _cipher(config: Path, *, create: bool) -> AESGCM:
    key = key_path(config)
    try:
        if create:
            key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = key.parent.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_mode & 0o077
            or directory.st_uid != os.geteuid()
        ):
            raise DeviceKeyError()
        if create and not key.exists():
            _provision(key)
        fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_mode & 0o077
                or info.st_uid != os.geteuid()
                or info.st_size != 32
            ):
                raise DeviceKeyError()
            value = f.read(33)
            if len(value) != 32:
                raise DeviceKeyError()
        return AESGCM(value)
    except OSError:
        raise DeviceKeyError(
            "The private configuration key is missing or unsafe. "
            "Check permissions or restore the original key and matching settings."
        ) from None


def _protected(name: str, value: Any) -> bool:
    # The schema of an uninstalled plugin is unavailable during migration.
    if name.startswith(("input_modules.", "devices.")) or is_credential_name(name):
        return True
    if isinstance(value, dict):
        return any(_protected(k, v) for k, v in value.items())
    if isinstance(value, list):
        return any(_protected("", item) for item in value)
    return False


def seal(config: Path, values: Mapping[str, Any], *, create: bool) -> dict:
    """Encrypt complete plugin records together, including the associated NAS address."""
    if ENVELOPE in values:
        raise DeviceKeyError("Unexpected encrypted settings inside the configuration.")
    public, private = {}, {}
    for name, value in values.items():
        if _protected(name, value):
            private[name] = value
        else:
            public[name] = value
    if private:
        nonce = os.urandom(12)
        data = json.dumps(private, separators=(",", ":"), allow_nan=False).encode()
        encrypted = _cipher(config, create=create).encrypt(nonce, data, _CONTEXT)
        public[ENVELOPE] = {
            "version": 1,
            "sealed": base64.b64encode(nonce + encrypted).decode(),
        }
    return public


def unseal(config: Path, stored: dict) -> tuple[dict, bool]:
    """Return the original flat settings and whether plaintext needs migration."""
    public = dict(stored)
    if ENVELOPE in public:
        envelope = public.pop(ENVELOPE)
        try:
            if (
                not isinstance(envelope, dict)
                or set(envelope) != {"version", "sealed"}
                or type(envelope["version"]) is not int
                or envelope["version"] != 1
                or not isinstance(envelope.get("sealed"), str)
            ):
                raise ValueError()
            data = base64.b64decode(envelope["sealed"], validate=True)
            if len(data) < 12 + 16:
                raise ValueError()
            private = json.loads(
                _cipher(config, create=False).decrypt(data[:12], data[12:], _CONTEXT)
            )
            if (
                not isinstance(private, dict)
                or not private
                or public.keys() & private.keys()
                or ENVELOPE in private
            ):
                raise ValueError()
        except (InvalidTag, ValueError, RecursionError):
            raise DeviceKeyError(
                "Cannot unlock saved settings. Restore the original key and matching settings."
            ) from None
    else:
        private = {}
    return public | private, any(_protected(k, v) for k, v in public.items())
