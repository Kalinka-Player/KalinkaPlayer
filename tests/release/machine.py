"""The streamer under test, reached the way its owner reaches it: over the
network, with an SSH login set up through the card's own settings files.

:class:`Machine` is any box running a Kalinka image. :class:`VirtualMachine`
is one this computer starts from a PC image; ``board.Board`` is a Raspberry Pi.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Callable, Iterator, Mapping, Optional

import httpx

from server_instance import free_port
from sound import SoundCard
from waiting import wait_until

logger = logging.getLogger(__name__)

SERVER_PORT = 8000
CONTROL_PORT = 8001
ACCOUNT = "tester"
#: The file on a card's boot partition that the first boot sets it up from.
CARD_SETTINGS = "custom.toml"
#: What runs on every box.
SERVICES = ("kalinka.service", "kalinka-renderer.service", "kalinka-supervisor.service", "kalinka-transcoder.service")
#: The journal's number for an error; worse ones are lower.
_ERROR = 3
_BOOT_TIMEOUT_S = 600.0
_SHUTDOWN_TIMEOUT_S = 180.0
#: What a partition table calls the partition a box starts from: FAT32 on a Raspberry Pi's card, EFI on a PC.
_BOOT_PARTITION_TYPES = {"c", "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"}


class CommandFailed(RuntimeError):
    pass


@dataclass(frozen=True)
class Login:
    """How to get onto a box: one key for its administrator and for root, and
    the administrator's password, which only sudo is ever given."""

    key: Path
    password: str = field(repr=False)
    account: str = ACCOUNT

    @classmethod
    def create(cls, directory: Path) -> "Login":
        """The login kept in ``directory``, made the first time."""
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        key, password = directory / "id_ed25519", directory / "password"
        if not key.exists():
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "kalinka-release-test", "-f", str(key)],
                check=True,
            )
        if not password.exists():
            password.touch(mode=0o600)
            password.write_text(secrets.token_urlsafe(18))
        return cls(key, password.read_text())

    @property
    def public_key(self) -> str:
        return self.key.with_suffix(".pub").read_text().strip()

    def card_settings(self) -> str:
        """The custom.toml that gives a freshly written card this login."""
        return (
            "config_version = 1\n\n"
            f'[system]\nhostname = "kalinka-test"\n\n'
            f'[user]\nname = "{self.account}"\npassword = "{self.password}"\npassword_encrypted = false\n\n'
            "[ssh]\nenabled = true\npassword_authentication = false\n"
            f'authorized_keys = ["{self.public_key}"]\n'
        )


class Machine:
    """A box running Kalinka, as root over SSH and as a client of its API."""

    #: What it plays, where something records that.
    sound: Optional[SoundCard] = None
    #: The output to choose in the renderer's settings, if not the one it comes with.
    output_device: Optional[str] = None

    def __init__(self, host: str, login: Login, *, ssh_port: int = 22,
                 server_port: int = SERVER_PORT, control_port: int = CONTROL_PORT) -> None:
        self.host = host
        self.login = login
        self.ssh_port = ssh_port
        self.base_url = f"http://{host}:{server_port}"
        self.control_url = f"http://{host}:{control_port}"
        self._tunnels: dict[int, int] = {}
        self._tunnel: Optional[subprocess.Popen] = None

    def _ssh(self, user: str) -> list[str]:
        return [
            # Getting in proves the box knows the test's key, so nothing else may do: -i alone falls back to one's own.
            "ssh", "-F", "none", "-S", "none", "-o", f'IdentityFile="{self.login.key}"', "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none", "-o", "PreferredAuthentications=publickey",
            "-p", str(self.ssh_port), "-o", "BatchMode=yes", "-o", "LogLevel=ERROR",
            # Every image makes its own host keys at first boot, on an address used before.
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
            f"{user}@{self.host}",
        ]

    def run(self, command: str, *, check: bool = True, input: Optional[bytes] = None,
            user: str = "root", timeout: float = 600.0) -> str:
        """Run a shell command and return what it printed. ``input`` is its
        standard input, which is also how a secret gets there: a command line
        shows in the process list and in this exception."""
        result = subprocess.run(
            [*self._ssh(user), command], input=input if input is not None else b"",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
        output = result.stdout.decode(errors="replace")
        if check and result.returncode != 0:
            raise CommandFailed(
                f"{command!r} exited {result.returncode} on {self.host}:\n"
                f"{output[-3000:]}{result.stderr.decode(errors='replace')[-3000:]}"
            )
        return output

    def feed(self, command: str, source: IO[bytes], *, timeout: float) -> None:
        """Run a shell command as root with ``source`` as its input, however long that is."""
        result = subprocess.run([*self._ssh("root"), command], stdin=source, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=timeout)
        if result.returncode:
            raise CommandFailed(f"{command!r} exited {result.returncode} on {self.host}:\n"
                                f"{result.stderr.decode(errors='replace')[-3000:]}")

    def spawn(self, command: str, output: IO[bytes]) -> subprocess.Popen:
        """Start a shell command as root that goes on until it is stopped, or its connection is."""
        return subprocess.Popen([*self._ssh("root"), command], stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.DEVNULL, start_new_session=True)

    def await_success(self, command: str, *, timeout: float, what: str) -> None:
        self._await(lambda: self.succeeds(command), timeout=timeout, what=what)

    def succeeds(self, command: str) -> bool:
        """Whether a shell command run as root succeeds; not if the box does not answer."""
        try:
            return subprocess.run(
                [*self._ssh("root"), command], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
            ).returncode == 0
        except subprocess.TimeoutExpired:
            return False

    def write(self, path: str, content: bytes, mode: str = "644") -> None:
        quoted = shlex.quote(path)
        self.run(f"install -D -m {mode} /dev/stdin {quoted}", input=content)

    def upload(self, source: Path, target: str) -> None:
        """Copy the contents of a folder into ``target`` on the box."""
        archive = subprocess.run(
            ["tar", "-C", str(source), "--owner=0", "--group=0", "--mode=a+rX", "-cf", "-", "."],
            check=True, stdout=subprocess.PIPE,
        ).stdout
        self.run(f"mkdir -p {shlex.quote(target)} && tar -C {shlex.quote(target)} -xf -", input=archive)

    def download(self, source: str, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as file:
            subprocess.run([*self._ssh("root"), f"cat {shlex.quote(source)}"], check=True,
                           stdin=subprocess.DEVNULL, stdout=file)

    def grant_root(self) -> None:
        """Let the login's key in as root as well, through the administrator's sudo."""
        key, keys = shlex.quote(self.login.public_key), "/root/.ssh/authorized_keys"
        self.run(
            "sudo -S -p '' sh -c "
            + shlex.quote(f"install -d -m 700 /root/.ssh && touch {keys} && chmod 600 {keys}"
                          # The line before may lack its end.
                          f" && {{ grep -qxF {key} {keys} || printf '\\n%s\\n' {key} >> {keys}; }}"),
            user=self.login.account, input=f"{self.login.password}\n".encode(),
        )

    def open_tunnel(self, box_port: int, local_port: int) -> None:
        """Make ``local_port`` of this computer the box's own ``box_port``."""
        self._tunnels[box_port] = local_port
        self._start_tunnels()

    def _start_tunnels(self) -> None:
        self._stop_tunnels()
        if not self._tunnels:
            return
        forwards = [argument for box, local in self._tunnels.items()
                    for argument in ("-R", f"{box}:127.0.0.1:{local}")]
        target = self._ssh("root")
        self._tunnel = subprocess.Popen(
            [*target[:-1], "-o", "ExitOnForwardFailure=yes", "-N", *forwards, target[-1]],
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        ports = " ".join(str(port) for port in self._tunnels)
        wait_until(
            lambda: self.succeeds(f"for p in {ports}; do (exec 3<>/dev/tcp/127.0.0.1/$p) || exit 1; done"),
            timeout=30, what="the tunnels to the box to open",
        )

    def _stop_tunnels(self) -> None:
        if self._tunnel is not None:
            self._tunnel.terminate()
            self._tunnel.wait()
            self._tunnel = None

    def start(self) -> None:
        """Switch the box on. One that stands on a table already is."""

    def listen(self) -> None:
        """Have :attr:`sound` hear what the box plays from here on, if anything can."""

    @contextmanager
    def apart(self) -> Iterator[None]:
        """Keep the box and the Kalinka devices around it from reaching each
        other for the length of the block. A virtual machine has none around it."""
        yield

    def stop(self) -> None:
        """Leave the box as someone's to use again, or switched off if this started it."""
        self._stop_tunnels()

    def server_version(self) -> Optional[str]:
        """The version the server answers with, or None while it does not."""
        try:
            response = httpx.get(f"{self.base_url}/server/version", timeout=5)
            response.raise_for_status()
            return response.json()["server_version"]
        except (httpx.HTTPError, ValueError, KeyError):
            return None

    def _await(self, condition: Callable[[], bool], *, timeout: float, what: str, interval: float = 1.0) -> None:
        """Wait for something the box does while it starts."""
        wait_until(condition, timeout=timeout, what=what, interval=interval)

    def wait_for_server(self, timeout: float = _BOOT_TIMEOUT_S) -> str:
        self._await(lambda: self.server_version() is not None, timeout=timeout, what="the server to answer")
        return self.server_version()

    def wait_for_login(self, user: str = "root", timeout: float = _BOOT_TIMEOUT_S) -> None:
        def answers() -> bool:
            try:
                self.run("true", user=user, timeout=20)
                return True
            except (CommandFailed, subprocess.TimeoutExpired):
                return False

        self._await(answers, timeout=timeout, what=f"an SSH login as {user}", interval=2.0)

    def boot_id(self) -> str:
        return self.run("cat /proc/sys/kernel/random/boot_id").strip()

    def reboot(self) -> None:
        """Restart the whole box and wait until its server answers again."""
        before = self.boot_id()
        self._stop_tunnels()
        self.run("systemctl reboot", check=False)

        def restarted() -> bool:
            try:
                return self.boot_id() != before
            except (CommandFailed, subprocess.TimeoutExpired):
                return False

        self._await(restarted, timeout=_BOOT_TIMEOUT_S, what="the box to restart", interval=2.0)
        self._start_tunnels()
        self.wait_for_server()

    def installed_packages(self) -> dict[str, str]:
        """Version by name, of the Kalinka packages dpkg has installed."""
        listed = self.run("dpkg-query -W -f='${db:Status-Status} ${Package} ${Version}\\n' 'kalinka-*'")
        rows = (line.split() for line in listed.splitlines())
        return {row[1]: row[2] for row in rows if row[0] == "installed"}

    def journal(self, unit: str, since: str = "") -> str:
        window = f"--since {shlex.quote(since)} " if since else ""
        return self.run(f"journalctl --no-pager -o short-iso {window}-u {shlex.quote(unit)}", check=False)

    def log_cursor(self) -> str:
        """Where the journal is now, for :meth:`faults` to read on from."""
        return self.run("journalctl --no-pager --show-cursor -n 0 -o cat").strip().removeprefix("-- cursor: ")

    def faults(self, cursor: str) -> list[str]:
        """What Kalinka's services have logged since ``cursor`` that tells of a
        fault: an error, or a traceback at any level."""
        units = " ".join(f"-u {unit}" for unit in SERVICES)
        read = f"journalctl --no-pager -o json --output-fields=PRIORITY,MESSAGE,_SYSTEMD_UNIT {units}"
        logged = self.run(f"{read} --after-cursor={shlex.quote(cursor)}")
        found, traceback = [], False
        for entry in map(json.loads, logged.splitlines()):
            message = entry.get("MESSAGE") or ""
            if isinstance(message, list):
                message = bytes(message).decode(errors="replace")
            traceback = message.startswith("Traceback (most recent call") or (traceback and message.startswith(" "))
            if traceback or int(entry.get("PRIORITY", 6)) <= _ERROR:
                found.append(f"{entry.get('_SYSTEMD_UNIT', 'systemd')}: {message}")
        return found


@dataclass(frozen=True)
class Hardware:
    memory_mb: int = 4096
    cpus: int = 4


class VirtualMachine(Machine):
    """A PC image started in QEMU, with a sound card whose output is a file.

    ``disk`` is written to; :func:`overlay` makes one that leaves the image it
    came from alone.
    """

    def __init__(self, disk: Path, login: Login, runtime: Path, hardware: Hardware = Hardware()) -> None:
        super().__init__("127.0.0.1", login, ssh_port=free_port(),
                         server_port=free_port(), control_port=free_port())
        self.disk = disk
        self._sound_file = runtime / "sound.wav"
        self.sound = SoundCard(self._sound_file)
        self._runtime = runtime
        self._hardware = hardware
        self._qemu: Optional[subprocess.Popen] = None

    def start(self) -> None:
        self._runtime.mkdir(parents=True, exist_ok=True)
        code, variables = _firmware()
        shutil.copyfile(variables, self._runtime / "vars.fd")
        ports = {self.ssh_port: 22, int(self.base_url.rsplit(":", 1)[1]): SERVER_PORT,
                 int(self.control_url.rsplit(":", 1)[1]): CONTROL_PORT}
        forwards = ",".join(f"hostfwd=tcp:127.0.0.1:{host}-:{guest}" for host, guest in ports.items())
        log = (self._runtime / "qemu.log").open("wb")
        self._qemu = subprocess.Popen(
            ["qemu-system-x86_64", "-machine", "q35", "-enable-kvm", "-cpu", "host",
             "-smp", str(self._hardware.cpus), "-m", str(self._hardware.memory_mb), "-nographic",
             "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
             "-drive", f"if=pflash,format=raw,unit=1,file={self._runtime / 'vars.fd'}",
             "-drive", f"file={self.disk},format={_disk_format(self.disk)},if=virtio,discard=unmap",
             "-nic", f"user,model=virtio-net-pci,{forwards}",
             "-audiodev", f"wav,id=sound,path={self._sound_file}",
             "-device", "intel-hda", "-device", "hda-output,audiodev=sound",
             "-serial", f"file:{self._runtime / 'serial.log'}", "-monitor", "none",
             "-qmp", f"unix:{self._qmp_path},server=on,wait=off"],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        log.close()

    @property
    def _qmp_path(self) -> Path:
        return self._runtime / "qmp.sock"

    def _await(self, condition: Callable[[], bool], *, timeout: float, what: str, interval: float = 1.0) -> None:
        """Gives up at once when QEMU has, and leaves a picture of the screen when time runs out."""
        def met() -> bool:
            if self._qemu is not None and self._qemu.poll() is not None:
                log = (self._runtime / "qemu.log").read_text(errors="replace")
                raise RuntimeError(f"QEMU exited with {self._qemu.returncode}:\n{log[-2000:]}")
            return condition()

        try:
            super()._await(met, timeout=timeout, what=what, interval=interval)
        except TimeoutError:
            self._screenshot()
            raise

    def _screenshot(self) -> None:
        """What is on the screen, where the kernel says why it stopped."""
        try:
            self._qmp("screendump", filename=str(self._runtime / "screen.png"), format="png")
        except (OSError, RuntimeError) as error:
            logger.warning("no screenshot: %s", error)

    def stop(self) -> None:
        """Shut down as the power button does, so the disk left is a clean one."""
        super().stop()
        if self._qemu is None:
            return
        if self._qemu.poll() is None:
            try:
                self._qmp("system_powerdown")
                self._qemu.wait(_SHUTDOWN_TIMEOUT_S)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                logger.warning("the machine did not power off (%s); stopping it", error)
                os.killpg(self._qemu.pid, signal.SIGKILL)
                self._qemu.wait()
        self._qemu = None

    def _qmp(self, command: str, **arguments: str) -> None:
        with socket.socket(socket.AF_UNIX) as channel:
            channel.settimeout(10)
            channel.connect(str(self._qmp_path))
            with channel.makefile("rw") as stream:
                stream.readline()
                for request in ({"execute": "qmp_capabilities"}, {"execute": command, "arguments": arguments}):
                    stream.write(json.dumps(request) + "\n")
                    stream.flush()
                    while True:
                        reply = json.loads(stream.readline())
                        if "error" in reply:
                            raise RuntimeError(f"{command}: {reply['error']['desc']}")
                        if "return" in reply:
                            break


def _disk_format(disk: Path) -> str:
    return "qcow2" if disk.suffix == ".qcow2" else "raw"


def _firmware() -> tuple[Path, Path]:
    """Plain UEFI firmware and its empty variable store, where this distribution keeps them."""
    for code, variables in (
        ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_VARS_4M.fd"),
        ("/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/OVMF/OVMF_VARS.fd"),
        ("/usr/share/edk2/ovmf/OVMF_CODE.fd", "/usr/share/edk2/ovmf/OVMF_VARS.fd"),
    ):
        if Path(code).exists() and Path(variables).exists():
            return Path(code), Path(variables)
    raise RuntimeError("no OVMF firmware found: install ovmf (Debian) or edk2-ovmf (Fedora)")


def write_card(image: Path, disk: Path, files: Mapping[str, bytes], *, size_gb: Optional[int] = None) -> None:
    """Write ``image`` to ``disk`` with ``files`` on its boot partition, as
    someone preparing a card does. ``size_gb`` leaves room to grow into, as a
    card has; without it the disk is as large as the image."""
    disk.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cp", "--reflink=auto", "--sparse=always", str(image), str(disk)], check=True)
    if size_gb is not None:
        os.truncate(disk, size_gb * 1024**3)
    offset = boot_partition_offset(disk)
    for name, content in files.items():
        subprocess.run(["mcopy", "-o", "-i", f"{disk}@@{offset}", "-", f"::{name}"], input=content, check=True)


def boot_partition_offset(image: Path) -> int:
    """Where the partition a box starts from, and a person can write to, begins in ``image``, in bytes."""
    table = json.loads(subprocess.run(["sfdisk", "--json", str(image)], check=True, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL).stdout)["partitiontable"]
    for partition in table["partitions"]:
        if partition["type"] in _BOOT_PARTITION_TYPES:
            return partition["start"] * table.get("sectorsize", 512)
    raise RuntimeError(f"{image} has no boot partition")


def overlay(backing: Path, disk: Path) -> Path:
    """A disk that starts as ``backing`` and keeps its own changes."""
    disk.unlink(missing_ok=True)
    subprocess.run(
        ["qemu-img", "create", "-q", "-f", "qcow2", "-F", _disk_format(backing),
         "-b", str(backing.resolve()), str(disk)],
        check=True,
    )
    return disk


def first_boot(machine: Machine) -> str:
    """Start a freshly written card; returns the version its server answers with."""
    machine.start()
    started = time.monotonic()
    machine.wait_for_login(machine.login.account)
    machine.grant_root()
    version = machine.wait_for_server()
    logger.info("first boot took %.0f s; the server is %s", time.monotonic() - started, version)
    return version
