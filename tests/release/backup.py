"""A full recovery backup, made and restored as the Supervisor's page does it."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import httpx

from machine import Machine

logger = logging.getLogger(__name__)

RECOVERY_KEY = "kalinka-recovery.key"
_TRANSFER_TIMEOUT_S = 1800.0
#: The Supervisor lets the server rest between two restarts.
_ATTEMPTS = 12


def recovery_key_path(machine: Machine) -> str:
    """Where the key is on the box: the boot partition's top level."""
    return machine.run(f"ls /boot/efi/{RECOVERY_KEY} /boot/firmware/{RECOVERY_KEY} 2>/dev/null | head -1").strip()


class _Page:
    """The Supervisor's page, which may change things only on the box it came from."""

    def __init__(self, machine: Machine) -> None:
        self._http = httpx.Client(base_url=machine.control_url, timeout=_TRANSFER_TIMEOUT_S,
                                  headers={"Origin": machine.control_url})
        self._http.headers["X-Kalinka-Server"] = self._http.get("/info").raise_for_status().json()["server_id"]

    def post(self, action: str, **kwargs: Any) -> dict[str, Any]:
        for attempt in range(_ATTEMPTS):
            response = self._http.post(f"/v1/backup/{action}", **kwargs)
            wait = response.headers.get("Retry-After")
            if response.is_success or wait is None or attempt == _ATTEMPTS - 1:
                break
            time.sleep(int(wait) + 1)
        if response.is_error:
            raise RuntimeError(f"the Supervisor refused to {action} a backup: {response.status_code} {response.text[:500]}")
        return response.json()

    def save(self, token: str, target: Path) -> None:
        with self._http.stream("GET", "/v1/backup/download", params={"token": token}) as response:
            response.raise_for_status()
            with target.open("wb") as file:
                for chunk in response.iter_bytes():
                    file.write(chunk)


def download_backup(machine: Machine, target: Path) -> None:
    page = _Page(machine)
    page.save(page.post("create", headers={"X-Kalinka-Backup-Mode": "full"})["token"], target)
    logger.info("the backup is %.1f MB", target.stat().st_size / 1e6)
    machine.wait_for_server()


def restore_backup(machine: Machine, archive: Path) -> dict[str, Any]:
    """Put ``archive`` back; returns what the Supervisor says is in it."""
    page = _Page(machine)
    checked = page.post("verify", content=archive.read_bytes(), headers={"Content-Type": "application/octet-stream"})
    page.post("restore", headers={"X-Kalinka-Backup": checked["token"]})
    logger.info("restored a backup of %s", checked["backup"]["version"])
    machine.wait_for_server()
    return checked["backup"]
