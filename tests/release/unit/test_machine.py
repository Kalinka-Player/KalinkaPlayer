"""What is said when a box does not start or a build on it fails."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Optional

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


def test_only_the_tests_own_key_is_ever_offered(tmp_path: Path):
    """ssh names one's own keys here where nothing else is left to offer, and the file of this one is not there."""
    key = tmp_path / "a folder" / "id_ed25519"
    command = Machine("box", Login(key, "secret"))._ssh("root")
    assert command[command.index("-F") + 1] == "none", "one's own configuration can add keys and connections"
    said = subprocess.run([command[0], "-G", *command[1:]], capture_output=True, text=True, check=True).stdout.splitlines()
    settings = [line.split(" ", 1) for line in said if " " in line]
    assert [value for name, value in settings if name == "identityfile"] == [str(key)]
    assert dict(settings)["identityagent"] == "none" and dict(settings)["preferredauthentications"] == "publickey"
    assert dict(settings)["controlmaster"] == "false" and dict(settings).get("controlpath", "none") == "none"


class _RootsFolder(Machine):
    """A box whose administrator's sudo works on a folder of this computer."""

    def __init__(self, root: Path) -> None:
        super().__init__("box", Login(root / "login", "secret"))
        self._root = root
        self.login.key.with_suffix(".pub").write_text("ssh-ed25519 AAAA the test's\n")

    def run(self, command: str, **_) -> str:
        script = shlex.split(command)[-1].replace("/root/.ssh", str(self._root / ".ssh"))
        return subprocess.run(["sh", "-c", script], check=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("before", [None, "", "ssh-rsa BBBB mine\n", "ssh-rsa BBBB mine"])
def test_letting_the_test_in_as_root_keeps_every_key_there_was(tmp_path: Path, before: Optional[str]):
    keys = tmp_path / ".ssh" / "authorized_keys"
    if before is not None:
        keys.parent.mkdir()
        keys.write_text(before)
    box = _RootsFolder(tmp_path)
    box.grant_root()
    box.grant_root()
    assert [line for line in keys.read_text().splitlines() if line] == [
        *filter(None, (before or "").splitlines()), "ssh-ed25519 AAAA the test's"]
    assert keys.stat().st_mode & 0o777 == 0o600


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
