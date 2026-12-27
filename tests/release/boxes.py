"""Where the boxes under test come from: machines this computer starts, or one
Raspberry Pi that writes its own card."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Mapping

from board import Board
from machine import Login, Machine, VirtualMachine, overlay, write_card

_DISK_GB = 24


class Boxes(ABC):
    #: The image they run, as release files name it.
    target: str
    #: Whether a box can be had again as a stage left it, after others have changed it.
    keeps_states: bool
    #: Whether an image can be put on them.
    takes_images: bool

    @abstractmethod
    def new(self, name: str, image: Path, files: Mapping[str, bytes]) -> Machine:
        """A box about to start ``image`` for the first time, with ``files`` on its boot partition."""

    @abstractmethod
    def again(self, name: str, left_as: str) -> Machine:
        """The box that was new as ``left_as``, as it was when it was last stopped."""


class VirtualBoxes(Boxes):
    target = "amd64"
    keeps_states = True
    takes_images = True

    def __init__(self, disks: Path, login: Login) -> None:
        self._disks = disks
        self._login = login

    def new(self, name: str, image: Path, files: Mapping[str, bytes]) -> Machine:
        disk = self._disks / f"{name}.raw"
        write_card(image, disk, files, size_gb=_DISK_GB)
        return self._machine(name, disk)

    def again(self, name: str, left_as: str) -> Machine:
        return self._machine(name, overlay(self._disks / f"{left_as}.raw", self._disks / f"{name}.qcow2"))

    def _machine(self, name: str, disk: Path) -> Machine:
        return VirtualMachine(disk, self._login, self._disks / f"{name}-run")


class OneBoard(Boxes):
    keeps_states = False
    takes_images = True

    def __init__(self, board: Board) -> None:
        self._board = board
        self.target = board.target

    def new(self, name: str, image: Path, files: Mapping[str, bytes]) -> Machine:
        self._board.install(image, files)
        return self._board

    def again(self, name: str, left_as: str) -> Machine:
        return self._board


class BoardAsFound(OneBoard):
    """A Raspberry Pi with the installation it has: used and upgraded, and
    never written an image to. It is to be as new, as the checks count what
    its library holds."""

    takes_images = False

    def new(self, name: str, image: Path, files: Mapping[str, bytes]) -> Machine:
        return self._board
