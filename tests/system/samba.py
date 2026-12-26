"""A Samba server in a rootless podman container.

Nothing on the host needs root: the container publishes its port on the
loopback interface and reads the share directory through a bind mount, so
the test writes files into that directory and the server sees them at once.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_CONTEXT = Path(__file__).with_name("smb")
_IMAGE = "localhost/kalinka-system-test-smb"
_START_TIMEOUT_S = 60.0


class SambaShare:
    """One directory exported twice: ``music`` for the named account and
    ``public`` for guests."""

    USERNAME = "kalinka"
    PASSWORD = "kalinka-pass"

    def __init__(self, share_dir: Path, port: int, name: str = "kalinka-system-test-smb") -> None:
        """``name`` is the container's; starting one removes any other of that name."""
        self.share_dir = share_dir
        self.port = port
        self._name = name

    @property
    def url(self) -> str:
        return f"smb://127.0.0.1:{self.port}/music"

    @property
    def guest_url(self) -> str:
        return f"smb://127.0.0.1:{self.port}/public"

    def start(self) -> None:
        self.share_dir.mkdir(parents=True, exist_ok=True)
        _podman("build", "-q", "-t", _IMAGE, str(_CONTEXT))
        _podman("rm", "-f", self._name, check=False)
        _podman(
            "run", "-d", "--rm", "--name", self._name,
            "-p", f"127.0.0.1:{self.port}:445",
            "-v", f"{self.share_dir}:/music:Z",
            _IMAGE,
        )
        try:
            deadline = time.monotonic() + _START_TIMEOUT_S
            while not _accepting(self.port):
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        f"Samba did not start listening on {self.port}:\n{self.logs()}"
                    )
                time.sleep(0.5)
        except BaseException:
            # Nothing else will: the fixture only takes ownership once
            # start() returns.
            self.stop()
            raise

    def stop(self) -> None:
        _podman("rm", "-f", self._name, check=False)

    @contextmanager
    def stalled(self) -> Iterator[None]:
        """Samba held where it stands, as a NAS that hangs: connections to it
        stay open and nothing on them is answered. It carries on from there
        once the block ends.

        ``podman pause`` needs cgroups a rootless container may not have, so
        each of the container's processes is stopped instead. A process forked
        while they were being listed is found by listing them again.
        """
        stopped: set[int] = set()
        try:
            while new := self._processes() - stopped:
                for pid in new:
                    _signal(pid, signal.SIGSTOP)
                stopped |= new
            yield
        finally:
            for pid in stopped:
                _signal(pid, signal.SIGCONT)

    def logs(self) -> str:
        return _podman("logs", self._name, check=False)

    def _processes(self) -> set[int]:
        """The container's first process on this host and all it descends to."""
        first = int(
            _podman("inspect", "--format", "{{.State.Pid}}", self._name).split()[0]
        )
        # A stopped container's pid is 0, which kill() takes to mean this
        # test's own process group.
        if first <= 0:
            raise RuntimeError(f"{self._name} is not running:\n{self.logs()}")
        children: dict[int, list[int]] = {}
        for stat in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = stat.read_text().rpartition(")")[2].split()
            except OSError:
                continue
            children.setdefault(int(fields[1]), []).append(int(stat.parent.name))
        found, waiting = set(), [first]
        while waiting:
            pid = waiting.pop()
            found.add(pid)
            waiting.extend(children.get(pid, ()))
        return found


def _podman(*args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["podman", *args], capture_output=True, text=True, timeout=600
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"podman {' '.join(args)} failed ({result.returncode}):\n"
            f"{result.stdout}{result.stderr}"
        )
    return result.stdout + result.stderr


def _signal(pid: int, sig: signal.Signals) -> None:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def _accepting(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except OSError:
        return False
