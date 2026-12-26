"""What is said when a box does not start or a build on it fails."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from image import run_logged
from machine import CommandFailed, Login, Machine, VirtualMachine


def test_a_machine_that_never_started_is_not_waited_for(tmp_path: Path):
    machine = VirtualMachine(tmp_path / "disk.raw", Login(tmp_path / "key", "secret"), tmp_path)
    (tmp_path / "qemu.log").write_text("Could not access KVM kernel module: Permission denied\n")
    machine._qemu = subprocess.Popen(["false"])
    machine._qemu.wait()
    for wait in (machine.wait_for_login, machine.wait_for_server):
        with pytest.raises(RuntimeError, match="KVM kernel module"):
            wait(timeout=30)


def test_a_box_that_stops_answering_has_not_succeeded(tmp_path: Path, monkeypatch):
    def hang(*_, timeout: float, **__):
        raise subprocess.TimeoutExpired("ssh", timeout)

    monkeypatch.setattr("machine.subprocess.run", hang)
    assert not Machine("box", Login(tmp_path / "key", "secret")).succeeds("true")


class _FailingBuilder:
    def run(self, command: str, **_) -> str:
        raise CommandFailed("exited 1")

    def download(self, source: str, target: Path) -> None:
        target.write_text("unpacking\nno space left on device\n")


def test_a_failed_image_build_leaves_its_log(tmp_path: Path):
    log = tmp_path / "build.log"
    with pytest.raises(RuntimeError, match="no space left on device"):
        run_logged(_FailingBuilder(), "build-image.sh", log)
    assert "unpacking" in log.read_text()
