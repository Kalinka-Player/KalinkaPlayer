"""A Kalinka server of its own, in a throwaway fakeroot.

Run through the same ``scripts/dev_run.sh`` a developer uses, so the test
exercises the launcher too — including the in-app restart it implements by
relaunching the server. :meth:`KalinkaInstance.install` sets the fakeroot up
with ``make dev-setup`` as well; a caller whose venv is already set up only
configures it.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, BinaryIO, Optional

import httpx

from waiting import wait_until

logger = logging.getLogger(__name__)

_START_TIMEOUT_S = 240.0
_STOP_TIMEOUT_S = 60.0
_HTTP_TIMEOUT_S = 60.0

#: How a record starts in the server's full log format.
_RECORD_START = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} ([A-Z]+) ")

#: Installs what the embedder would, with the pins it would use.
_INSTALL_OPTIONAL_PACKAGES = """
import sys
from kalinka_plugin_localfiles.optional_packages import OPTIONAL_PACKAGES
from kalinka_plugin_localfiles.pip_utils import ensure_package
sys.exit(0 if all([ensure_package(key) for key in OPTIONAL_PACKAGES]) else 1)
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ServerRecord:
    """A test server's process group, named by a file in a directory runs
    share, which the run that started the server keeps locked until it stops
    it.

    A run that never reaches :meth:`KalinkaInstance.stop` — pytest killed
    outright, a crash that skipped fixture teardown — leaves its server's
    group behind, and the kernel drops the run's lock as it dies. So a file
    nobody locks names an abandoned server, and a locked one a server a live
    run still needs: runs side by side never kill each other's.
    """

    def __init__(self, directory: Path, pgid: int) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._path = directory / f"{pgid}.pid"
        # Locked before it takes the name a reaper looks for.
        staged = self._path.with_suffix(".new")
        self._file: BinaryIO = staged.open("wb")
        fcntl.flock(self._file, fcntl.LOCK_EX)
        staged.rename(self._path)

    def release(self) -> None:
        self._path.unlink(missing_ok=True)
        self._file.close()

    @staticmethod
    def reap_abandoned(directory: Path) -> None:
        """Kill every server ``directory`` names whose run is gone."""
        for path in directory.glob("*.pid"):
            try:
                record = path.open("rb")
            except FileNotFoundError:
                continue
            with record:
                try:
                    fcntl.flock(record, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if path.stem.isdigit():
                    _kill_launcher_group(int(path.stem))
                path.unlink(missing_ok=True)


def _kill_launcher_group(pgid: int) -> None:
    try:
        cmdline = Path(f"/proc/{pgid}/cmdline").read_bytes()
    except OSError:
        return
    # The group is gone and its id taken by something else.
    if b"dev_run.sh" not in cmdline:
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return
    logger.warning("killed an abandoned kalinka test server (pgid %d)", pgid)


class KalinkaInstance:
    def __init__(
        self, repo_root: Path, prefix: Path, port: int, venv: Path, pid_dir: Path
    ) -> None:
        self.repo_root = repo_root
        self.prefix = prefix
        self.port = port
        self.venv = venv
        self.base_url = f"http://127.0.0.1:{port}"
        self.config_path = prefix / "etc/kalinka/kalinka_conf.cfg"
        self.state_dir = prefix / "var/lib/kalinka"
        self.db_path = self.state_dir / "localfiles.db"
        self.models_dir = self.state_dir / "models"
        self.music_dir = prefix / "srv/kalinka/music"
        self.log_path = prefix / "var/log/kalinka/server.log"
        self.launcher_log = prefix / "dev_run.out"
        self._pid_dir = pid_dir
        self._record: Optional[ServerRecord] = None
        self._proc: Optional[subprocess.Popen] = None
        self._launcher_out = None
        self._http = httpx.Client(base_url=self.base_url, timeout=_HTTP_TIMEOUT_S)

    @property
    def server_id(self) -> str:
        return (self.state_dir / "server_id").read_text().strip()

    def install(self, overrides: dict[str, Any], models_cache: Path) -> None:
        """Seed the fakeroot: config first (dev-setup keeps an existing one),
        then the editable installs and Smart Search's packages, then the model
        cache in place of the model directory so downloads survive between runs.

        Runnable again over a prefix a previous attempt left half-built: a
        caller that reuses its fakeroot should not have to delete one by hand
        because the first attempt died after the symlink and before the
        database.
        """
        self.configure(overrides)
        result = subprocess.run(
            ["make", "dev-setup", f"KALINKA_PREFIX={self.prefix}", f"VENV={self.venv}"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
            timeout=900,
        )
        if result.returncode != 0:
            raise RuntimeError(f"make dev-setup failed:\n{result.stdout}{result.stderr}")
        self._install_optional_packages()
        models_cache.mkdir(parents=True, exist_ok=True)
        self.models_dir.parent.mkdir(parents=True, exist_ok=True)
        if self.models_dir.is_symlink():
            self.models_dir.unlink()
        self.models_dir.symlink_to(models_cache, target_is_directory=True)

    def _install_optional_packages(self) -> None:
        """Install Smart Search's packages before the server first starts.

        Left to that start, a worker installs some and the rest wait for a
        restart, which would run a second pip beside the worker's.
        """
        result = subprocess.run(
            [str(self.venv / "bin" / "python"), "-c", _INSTALL_OPTIONAL_PACKAGES],
            env={**os.environ, "KALINKA_PREFIX": str(self.prefix)},
            capture_output=True,
            text=True,
            timeout=900,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"installing Smart Search's packages failed:\n{result.stdout}{result.stderr}"
            )

    def configure(self, overrides: dict[str, Any]) -> None:
        """Write the server's config: what every test server needs, then
        ``overrides``. Takes effect at the next start."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        config = {
            "base_config.server.interface": "lo",
            "base_config.server.port": self.port,
            "base_config.server.service_name": "Kalinka test server",
            "base_config.server.oobe_complete": True,
            **overrides,
        }
        self.config_path.write_text(json.dumps(config, indent=2))

    def start(self, env: Optional[dict[str, str]] = None) -> None:
        """Launch the server. ``env`` is added to its environment, and so to
        that of every worker process it starts."""
        ServerRecord.reap_abandoned(self._pid_dir)
        self._launcher_out = open(self.launcher_log, "ab")
        self._proc = subprocess.Popen(
            [str(self.repo_root / "scripts/dev_run.sh")],
            cwd=self.repo_root,
            env={
                **os.environ,
                **(env or {}),
                "KALINKA_PREFIX": str(self.prefix),
                "VENV": str(self.venv),
            },
            stdout=self._launcher_out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._record = ServerRecord(self._pid_dir, self._proc.pid)
        self._wait_reachable()

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        self._launcher_out.close()
        if self._record is not None:
            self._record.release()
            self._record = None

    def restart(self) -> None:
        """The in-app restart: the server asks for one, the launcher relaunches it."""
        seen = self.launcher_log.stat().st_size
        self.put("/server/restart", json={})
        wait_until(
            lambda: b"relaunching" in self.launcher_log.read_bytes()[seen:],
            timeout=_STOP_TIMEOUT_S,
            what="the launcher to relaunch the server",
        )
        self._wait_reachable()

    def _wait_reachable(self) -> None:
        def reachable() -> bool:
            if self._proc.poll() is not None:
                raise RuntimeError(
                    f"the server exited with {self._proc.returncode}:\n{self.log_tail()}"
                )
            return self.alive()

        wait_until(reachable, timeout=_START_TIMEOUT_S, what="the server to answer")

    def alive(self) -> bool:
        try:
            return self._http.get("/server/version").status_code == 200
        except httpx.HTTPError:
            return False

    def get(self, path: str, **params: Any) -> Any:
        response = self._http.get(path, params=params)
        response.raise_for_status()
        return response.json()

    def put(self, path: str, **kwargs: Any) -> Any:
        response = self._http.put(path, **kwargs)
        response.raise_for_status()
        return response.json()

    def post(self, path: str, **kwargs: Any) -> Any:
        response = self._http.post(path, **kwargs)
        response.raise_for_status()
        return response.json()

    def raw(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return self._http.request(method, url, **kwargs)

    def indexer_status(self) -> dict[str, Any]:
        return self.get("/indexer/status").get("localfiles", {})

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        connection = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(sql, params).fetchall()
        finally:
            connection.close()

    def tracks(self) -> dict[str, sqlite3.Row]:
        """Every indexed track, keyed by the location the library recorded."""
        return {
            row["file_path"]: row
            for row in self.rows(
                "SELECT id, title, file_path, album_id, artist_id, duration, enriched "
                "FROM tracks"
            )
        }

    def log_size(self) -> int:
        try:
            return self.log_path.stat().st_size
        except OSError:
            return 0

    def log_since(self, offset: int) -> str:
        """What the server has logged past ``offset`` bytes, a
        :meth:`log_size` taken earlier."""
        try:
            with open(self.log_path, "rb") as log:
                log.seek(offset)
                return log.read().decode(errors="replace")
        except OSError:
            return ""

    def log_records(self, offset: int = 0) -> list[tuple[str, str]]:
        """What the server has logged past ``offset`` bytes, record by record,
        as its level and its text. The lines after a record's own, such as
        its traceback, are part of its text; lines before the first record
        come with an empty level."""
        records: list[tuple[str, str]] = []
        level, lines = "", []
        for line in self.log_since(offset).splitlines():
            start = _RECORD_START.match(line)
            if start:
                if lines:
                    records.append((level, "\n".join(lines)))
                level, lines = start.group(1), []
            lines.append(line)
        if lines:
            records.append((level, "\n".join(lines)))
        return records

    def faults(self, offset: int = 0) -> list[str]:
        """The records past ``offset`` bytes that tell of a fault: an error,
        or a traceback at any level."""
        return [
            text
            for level, text in self.log_records(offset)
            if level in ("ERROR", "CRITICAL") or "Traceback (most recent call" in text
        ]

    def log_tail(self, lines: int = 80) -> str:
        try:
            text = self.log_path.read_text(errors="replace")
        except OSError:
            return "(no server log)"
        return "\n".join(text.splitlines()[-lines:])
