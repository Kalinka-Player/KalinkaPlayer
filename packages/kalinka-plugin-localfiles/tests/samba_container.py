"""A real Samba server in rootless podman, for the opt-in live tests.

Run them with ``KALINKA_SMB_TEST=1``. The image is built from
``tests/system/smb`` the first time it is missing.
"""

import contextlib
import os
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path
from typing import Iterator, NamedTuple, Optional

import numpy as np
import pytest
import soundfile as sf
from mutagen.flac import FLAC

from kalinka_plugin_localfiles.storage.smb import SmbCredentials, SmbStorage

IMAGE = "localhost/kalinka-system-test-smb:latest"
CONTEXT = Path(__file__).resolve().parents[3] / "tests/system/smb"
#: The account the image's ``smb.conf`` lets read the ``music`` share.
ACCOUNT = dict(username="kalinka", password="kalinka-pass")

only_when_enabled = pytest.mark.skipif(
    os.environ.get("KALINKA_SMB_TEST") != "1",
    reason="set KALINKA_SMB_TEST=1 for Samba tests",
)


class Served(NamedTuple):
    """A running server: its container, and the share URL it answers on."""

    name: str
    root: str
    port: int


def podman(*args, check=True):
    result = subprocess.run(
        ["podman", *args], capture_output=True, text=True, timeout=180
    )
    if check and result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def free_port() -> int:
    """A port to publish on, for a test that serves twice on the same one."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextlib.contextmanager
def samba(
    music: Path,
    conf: Path = CONTEXT / "smb.conf",
    *,
    port: Optional[int] = None,
    hostname: Optional[str] = None,
) -> Iterator[Served]:
    """Serve ``music`` as the share ``music`` until the block ends.

    @param port The host port to publish on; any free one when None.
    @param hostname The server's name, from which Samba derives the volume
        serial a client sees; the container's own when None.
    """
    if shutil.which("podman") is None:
        pytest.fail("SMB integration tests need rootless podman")
    if subprocess.run(["podman", "image", "exists", IMAGE]).returncode:
        podman("build", "-q", "-t", IMAGE, str(CONTEXT))
    name = "kalinka-smb-test-" + uuid.uuid4().hex[:10]
    options = ["--hostname", hostname] if hostname else []
    publish = f"127.0.0.1:{port or ''}:445"
    try:
        podman(
            "run", "-d", "--name", name, *options, "-p", publish,
            "-v", f"{music}:/music:Z", "-v", f"{conf}:/etc/samba/smb.conf:ro,Z",
            IMAGE,
        )
        published = int(podman("port", name, "445/tcp").rsplit(":", 1)[-1])
        root = f"smb://127.0.0.1:{published}/music"
        storage = SmbStorage(SmbCredentials(**ACCOUNT))
        try:
            deadline = time.monotonic() + 20
            while not storage.probe_root_blocking(root).available:
                if time.monotonic() > deadline:
                    pytest.fail(podman("logs", name))
                time.sleep(0.1)
        finally:
            storage.close()
        yield Served(name, root, published)
    finally:
        podman("rm", "-f", name, check=False)


def audio(tmp_path: Path, title: str, album: str = "Album") -> bytes:
    """A short silent FLAC tagged with ``title`` and ``album``."""
    path = tmp_path / "track.flac"
    sf.write(path, np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    tags = FLAC(path)
    tags["title"], tags["artist"], tags["album"] = title, "Artist", album
    tags.save()
    return path.read_bytes()
