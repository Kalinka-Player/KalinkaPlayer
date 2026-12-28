"""A Raspberry Pi that writes its own card."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import pytest

import flash
from board import _PRIVATE, Board, target_of
from boxes import BoardAsFound, OneBoard, VirtualBoxes
from machine import CommandFailed, Login, boot_partition_offset, write_card
from run import DEFAULT_BOARD_WORK, DEFAULT_WORK, _arguments, _stages, main
from stages import Bench, Options, Workspace


@pytest.mark.parametrize("model, target", [
    ("Raspberry Pi 5 Model B Rev 1.0", "rpi5-arm64"), ("Raspberry Pi 500 Rev 1.0", "rpi5-arm64"),
    ("Raspberry Pi Compute Module 5 Rev 1.0", "rpi5-arm64"), ("Raspberry Pi 4 Model B Rev 1.4", "rpi234-arm64"),
    ("Raspberry Pi 400 Rev 1.0", "rpi234-arm64"), ("Raspberry Pi 3 Model B Plus Rev 1.3", "rpi234-arm64"),
    ("Raspberry Pi Zero 2 W Rev 1.0", "rpi234-arm64"),
])
def test_a_board_gets_the_image_made_for_it(model: str, target: str):
    assert target_of(model) == target


@pytest.mark.parametrize("model", ["", "Raspberry Pi Model B Rev 2", "Raspberry Pi Zero W Rev 1.1"])
def test_a_box_without_a_full_image_is_refused(model: str):
    with pytest.raises(SystemExit, match="no full Kalinka image"):
        target_of(model)


class _Stranger(Board):
    """A box that takes no login of this test's."""

    def succeeds(self, command: str) -> bool:
        return False

    def run(self, command: str, **_) -> str:
        raise CommandFailed("Permission denied (publickey)")


def test_a_box_that_does_not_know_the_test_is_never_written_to(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("board.write_over_network", lambda *_: pytest.fail("it was written to"))
    board = _Stranger("someones-streamer.local", Login(tmp_path / "key", "secret"), tmp_path / "board")
    with pytest.raises(SystemExit, match="run.py card"):
        board.install(tmp_path / "image.img", {})


class _Drive:
    """A box whose drive keeps what it is sent, but for the first ``bad`` times,
    and whose connection is lost while it is sent the first ``lost`` times."""

    host = "box"

    def __init__(self, size: int, *, bad: int = 0, lost: int = 0, in_memory: bool = False) -> None:
        self.size, self.bad, self.lost, self.sent, self.commands = size, bad, lost, 0, []
        self.in_memory = in_memory

    def succeeds(self, command: str) -> bool:
        assert command == flash._IN_MEMORY
        return self.in_memory

    def run(self, command: str, **_) -> str:
        self.commands.append(command)
        if command == "bash -s":
            self.in_memory = True
        if command == flash._DRIVE:
            assert not self.in_memory, "lsblk is not in memory"
            return "mmcblk0\n"
        if flash._NOTED_DRIVE in command:
            return "mmcblk0\n"
        if command.startswith("blockdev"):
            return f"{self.size}\n"
        if command.startswith("dd if=/dev/mmcblk0"):
            kept = b"spoilt" if self.sent <= self.bad else self.content
            return f"{hashlib.sha256(kept).hexdigest()}  -\n"
        return ""

    def await_success(self, command: str, **_) -> None:
        assert self.succeeds(command)

    def feed(self, command: str, source, **_) -> None:
        assert "of=/dev/mmcblk0" in command
        self.content = subprocess.run(["gzip", "-dc"], stdin=source, stdout=subprocess.PIPE, check=True).stdout
        self.sent += 1
        if self.sent <= self.lost:
            raise CommandFailed("Connection to box closed by remote host")

    @property
    def restarted(self) -> bool:
        return "sysrq-trigger" in self.commands[-1]


@pytest.fixture
def image(tmp_path: Path) -> Path:
    path = tmp_path / "new.img"
    path.write_bytes(b"an image" * 1000)
    return path


@pytest.mark.parametrize("bad, sent", [(0, 1), (1, 2)])
def test_a_drive_is_written_until_it_reads_back(image: Path, bad: int, sent: int):
    drive = _Drive(10**6, bad=bad)
    flash.write_over_network(drive, image)
    assert drive.sent == sent and drive.content == image.read_bytes() and drive.restarted


def test_a_lost_connection_is_no_end_of_the_writing(image: Path):
    drive = _Drive(10**6, lost=1)
    flash.write_over_network(drive, image)
    assert drive.sent == 2 and drive.content == image.read_bytes() and drive.restarted
    # What the first writer still held back must not land on the second one's.
    assert drive.commands.count(flash._STOP_WRITING) == 2


@pytest.mark.parametrize("trouble", [{"bad": 3}, {"lost": 3}])
def test_a_box_that_could_not_be_written_can_be_tried_again(image: Path, trouble: dict[str, int]):
    drive = _Drive(10**6, **trouble)
    with pytest.raises(RuntimeError, match="run this stage again"):
        flash.write_over_network(drive, image)
    assert not drive.restarted
    flash.write_over_network(drive, image)
    assert drive.content == image.read_bytes() and drive.restarted
    assert drive.commands.count("bash -s") == 1


def test_a_drive_too_small_is_left_alone(image: Path):
    drive = _Drive(100)
    with pytest.raises(RuntimeError, match="needs 8000 bytes"):
        flash.write_over_network(drive, image)
    assert drive.sent == 0 and not any("mount" in command for command in drive.commands)


@pytest.mark.parametrize("table", [
    "label: dos\nstart=16384, size=65536, type=c, bootable\nstart=81920, type=83\n",
    "label: gpt\nstart=2048, size=2048, type=21686148-6449-6E6F-744E-656564454649\n"
    "start=16384, size=65536, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B\n",
], ids=["Raspberry Pi", "PC"])
def test_files_go_onto_the_partition_the_box_starts_from(tmp_path: Path, table: str):
    image, disk = tmp_path / "a.img", tmp_path / "disk.raw"
    with image.open("wb") as file:
        file.truncate(64 * 1024**2)
    subprocess.run(["sfdisk", "--quiet", str(image)], input=table.encode(), check=True)
    offset = boot_partition_offset(image)
    assert offset == 16384 * 512
    if shutil.which("mformat") is None:
        pytest.skip("found the partition; writing to it needs mtools")
    subprocess.run(["mformat", "-i", f"{image}@@{offset}", "-F", "-T", "65536", "::"], check=True)
    write_card(image, disk, {"custom.toml": b"old"})
    write_card(disk, disk.with_suffix(".again"), {"custom.toml": b"new"}, size_gb=1)
    assert disk.stat().st_size == image.stat().st_size and disk.with_suffix(".again").stat().st_size == 1024**3
    read = subprocess.run(["mtype", "-i", f"{disk.with_suffix('.again')}@@{offset}", "::custom.toml"],
                          stdout=subprocess.PIPE, check=True).stdout
    assert read == b"new"


class _Playing(Board):
    """A board that notes what is done to it, in order."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__("box", Login(tmp_path / "key", "secret"), tmp_path / "board")
        self.done: list[str] = []
        self._recorder = self

    def start(self) -> None:
        self.done.append("record")

    def stop(self) -> None:
        self.done.append("stop recording")

    def run(self, command: str, **_) -> str:
        self.done.append(command)
        return ""


def test_the_renderer_asks_for_the_rates_only_once_they_are_those_recorded(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("machine.Machine.reboot", lambda board: board.done.append("reboot"))
    board = _Playing(tmp_path)
    board.listen()
    assert board.done == ["record", "systemctl restart kalinka-renderer.service"]
    board.done.clear()
    board.reboot()
    assert board.done == ["stop recording", "reboot", "record", "systemctl restart kalinka-renderer.service"]


class _OnSomeonesNetwork(Board):
    def __init__(self, folder: Path, here: str = "10.0.0.2", **answers: str) -> None:
        super().__init__("box", Login(folder / "key", "secret"), folder)
        self.done: list[str] = []
        self.files: dict[str, str] = {}
        self._answers = {"echo ${SSH": here, "ip -4 route show table all": answers.get("on_link", "203.0.113.0/24\n"),
                         "ip -4 route show default": "10.0.0.1\n", "sed -n 's/^nameserver": "10.0.0.1\n9.9.9.9\n",
                         "set -e; for a in": answers.get("reached", "")}

    def run(self, command: str, **_) -> str:
        self.done.append(command)
        return next((answer for start, answer in self._answers.items() if command.startswith(start)), "")

    def write(self, path: str, content: bytes, mode: str = "644") -> None:
        self.files[path] = content.decode()


def test_a_board_is_kept_apart_from_the_streamers_around_it(tmp_path: Path):
    board = _OnSomeonesNetwork(tmp_path)
    with pytest.raises(RuntimeError):
        with board.apart():
            (unit,) = board.files.values()
            assert board.done[-1] == "systemctl restart kalinka-renderer.service"
            raise RuntimeError("a stage failed")
    added = [line.split("ip ", 1)[1] for line in unit.splitlines() if line.startswith("ExecStart=/")]
    assert added == [
        "-4 rule add to 10.0.0.1 lookup main priority 100", "-4 rule add to 10.0.0.2 lookup main priority 100",
        "-4 rule add to 9.9.9.9 lookup main priority 100",
        *(f"-4 rule add to {network} unreachable priority 101" for network in sorted([*_PRIVATE, "203.0.113.0/24"])),
        "-6 rule add unreachable priority 101",
    ]
    assert unit.count("ExecStop=-") == len(added)
    assert board.done[-1].startswith("systemctl disable --now kalinka-release-test-apart.service")


def test_a_board_reached_in_a_way_that_would_be_cut_is_left_alone(tmp_path: Path):
    board = _OnSomeonesNetwork(tmp_path, here="fe80::1")
    with pytest.raises(SystemExit, match="IPv4"):
        with board.apart():
            pytest.fail("the connection was cut")
    assert not board.files


@pytest.mark.parametrize("on_link", ["", "default\n10.0.0.0/24\n"])
def test_a_board_on_a_network_nobody_can_tell_is_left_alone(tmp_path: Path, on_link: str):
    board = _OnSomeonesNetwork(tmp_path, on_link=on_link)
    with pytest.raises(SystemExit, match="on no network"):
        with board.apart():
            pytest.fail("nothing says who is near it")
    assert not board.files


def test_no_stage_runs_on_a_board_that_still_reaches_others(tmp_path: Path):
    board = _OnSomeonesNetwork(tmp_path, reached="10.0.0.50\n")
    with pytest.raises(SystemExit, match="still reaches 10.0.0.50"):
        with board.apart():
            pytest.fail("the stage began")
    assert board.done[-1].startswith("systemctl disable --now kalinka-release-test-apart.service")


class _InNamespace(Board):
    """A board whose commands run in a network namespace of this computer."""

    def __init__(self, folder: Path, holder: subprocess.Popen) -> None:
        super().__init__("box", Login(folder / "key", "secret"), folder)
        self._enter = ["nsenter", "--preserve-credentials", "-U", "-n", "-t", str(holder.pid), "bash", "-c"]
        self._unit = ""

    def shell(self, command: str) -> subprocess.CompletedProcess:
        return subprocess.run([*self._enter, command], capture_output=True, text=True,
                              env={**os.environ, "SSH_CONNECTION": "10.0.0.2 50000 10.0.0.7 22"})

    def run(self, command: str, *, check: bool = True, **_) -> str:
        if command.startswith("systemctl"):
            step = "ExecStart=" if "enable --now" in command else "ExecStop=" if "disable --now" in command else None
            lines = [line.removeprefix(step) for line in self._unit.splitlines() if step and line.startswith(step)]
            command = "\n".join(line.removeprefix("-") + ("" if line.startswith("-") else " || exit 1") for line in lines)
            command += "\ntrue"
        elif "resolv.conf" in command:
            return "10.0.0.1\n"
        result = self.shell(command)
        if check and result.returncode:
            raise CommandFailed(result.stderr)
        return result.stdout

    def write(self, path: str, content: bytes, mode: str = "644") -> None:
        self._unit = content.decode()

    def reaches(self, address: str) -> bool:
        return self.shell(f"ip route get {address}").returncode == 0


@pytest.fixture
def namespace(tmp_path: Path) -> Iterator[_InNamespace]:
    """On a home network whose routes did not come from the kernel, with another network behind a second router."""
    try:
        subprocess.run(["unshare", "-rn", "ip", "link", "add", "home", "type", "dummy"], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("this computer gives nobody a network namespace of their own")
    holder = subprocess.Popen(["unshare", "-rn", "sh", "-c", "echo ready; exec sleep 60"], stdout=subprocess.PIPE)
    try:
        holder.stdout.readline()
        board = _InNamespace(tmp_path, holder)
        board.run("""set -e
            ip link set lo up; ip link add home type dummy; ip link set home up
            ip address add 10.0.0.7/24 dev home noprefixroute
            ip route add 10.0.0.0/24 dev home proto static scope link
            ip route add 203.0.113.0/24 dev home proto static scope link
            ip route add 192.168.9.0/24 via 10.0.0.9 proto static
            ip route add default via 10.0.0.1""")
        yield board
    finally:
        holder.kill()
        holder.communicate()


_OTHERS = ("10.0.0.50", "203.0.113.5", "192.168.9.5", "fe80::1 oif home")


def test_a_board_kept_apart_reaches_only_the_test_and_the_internet(namespace: _InNamespace):
    assert all(map(namespace.reaches, _OTHERS))
    with namespace.apart():
        assert not any(map(namespace.reaches, _OTHERS))
        assert all(map(namespace.reaches, ("10.0.0.1", "10.0.0.2", "1.1.1.1")))
    assert all(map(namespace.reaches, _OTHERS))


def test_a_rule_that_lets_someone_through_is_noticed(namespace: _InNamespace):
    namespace.run("ip rule add to 10.0.0.50 lookup main priority 50; ip neighbour add 10.0.0.50 dev home lladdr 02:00:00:00:00:01")
    with pytest.raises(SystemExit, match="still reaches 10.0.0.50"):
        with namespace.apart():
            pytest.fail("the stage began")
    assert all(map(namespace.reaches, _OTHERS))


@pytest.fixture
def boxes(tmp_path: Path) -> OneBoard:
    board = Board("box", Login(tmp_path / "key", "secret"), tmp_path / "board")
    board._target = "rpi5-arm64"
    return OneBoard(board)


def test_everything_but_the_baseline_runs_on_one_card(tmp_path: Path, boxes: OneBoard):
    assert _stages(["all"], boxes) == ["build", "seed", "upgrade", "image", "fresh"]
    assert "baseline" in _stages(["all"], VirtualBoxes(tmp_path, Login(tmp_path / "key", "secret")))
    assert _stages(["fresh", "seed"], boxes) == ["seed", "fresh"]


def test_a_board_as_found_is_never_written_to(tmp_path: Path, monkeypatch):
    board = Board("box", Login(tmp_path / "key", "secret"), tmp_path / "board")
    board._target = "rpi5-arm64"
    monkeypatch.setattr(Board, "install", lambda *_: pytest.fail("its card was written"))
    boxes = BoardAsFound(board)
    assert boxes.new("published", tmp_path / "published.img", {}) is board
    assert _stages(["all"], boxes) == ["build", "seed", "upgrade"]
    monkeypatch.setattr(Workspace, "load_candidate", lambda _: SimpleNamespace(arch="arm64"))
    bench = Bench(Workspace(tmp_path), Options("v1"), tmp_path, Login(tmp_path / "key", "secret"), boxes)
    with pytest.raises(SystemExit, match="as it was found"):
        bench.fresh()


def test_only_a_named_board_can_be_taken_as_found():
    assert _arguments(["all", "--box", "--as-found"]).as_found
    with pytest.raises(SystemExit):
        _arguments(["all", "--as-found"])


@pytest.mark.parametrize("regressed", [False, True])
def test_a_report_asks_nothing_of_the_board(tmp_path: Path, monkeypatch, regressed: bool):
    monkeypatch.setattr("signal.signal", lambda *_: None)
    monkeypatch.setattr(Board, "let_in", lambda _: pytest.fail("the board was asked"))
    monkeypatch.setattr(Workspace, "write_report", lambda self: (self.root / "REPORT.md", regressed))
    assert main(["report", "--box", "--work", str(tmp_path)]) == int(regressed)


def test_a_board_does_not_take_the_virtual_machines_folder(tmp_path: Path):
    assert _arguments(["all"]).work == DEFAULT_WORK
    assert _arguments(["all", "--box"]).work == _arguments(["all", "--box", "10.0.0.7"]).work == DEFAULT_BOARD_WORK
    assert _arguments(["all", "--box", "--work", str(tmp_path)]).work == tmp_path


def test_a_candidate_for_another_processor_is_refused(tmp_path: Path, boxes: OneBoard, monkeypatch):
    class _ForPc:
        arch = "amd64"

    monkeypatch.setattr(Workspace, "load_candidate", lambda _: _ForPc)
    with pytest.raises(SystemExit, match="build it again"):
        Bench(Workspace(tmp_path), Options("v1"), tmp_path, Login(tmp_path / "key", "secret"), boxes)
