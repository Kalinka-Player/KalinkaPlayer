"""A Raspberry Pi set aside for this test, with nobody near it."""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path
from typing import Mapping, Optional

from flash import write_over_network
from machine import SERVER_PORT, CommandFailed, Login, Machine, write_card
from sound import LOOPBACK, LoopbackRecorder

logger = logging.getLogger(__name__)

#: The name :meth:`Login.card_settings` gives a box, as the network knows it.
DEFAULT_ADDRESS = "kalinka-test.local"
_TARGETS = {
    r"Raspberry Pi (Compute Module )?5": "rpi5-arm64",
    r"Raspberry Pi (Compute Module )?[34]|Raspberry Pi Zero 2": "rpi234-arm64",
}


def target_of(model: str) -> str:
    """The image for a board, by the model it gives itself."""
    for pattern, target in _TARGETS.items():
        if re.match(pattern, model):
            return target
    raise SystemExit(f"there is no full Kalinka image for a {model or 'box that is no Raspberry Pi'}")


class Board(Machine):
    """It writes its own card, and plays into a loopback sound device that is
    recorded here, so it needs neither a hand nor a DAC.

    Only a box that already takes the test's own login is ever written to.
    """

    output_device = LOOPBACK

    def __init__(self, host: str, login: Login, runtime: Path, *, ssh_port: int = 22,
                 server_port: int = SERVER_PORT, control_port: Optional[int] = None) -> None:
        ports = {} if control_port is None else {"control_port": control_port}
        super().__init__(host, login, ssh_port=ssh_port, server_port=server_port, **ports)
        self._runtime = runtime
        self._recorder = LoopbackRecorder(self, runtime / "sound.raw")
        self.sound = self._recorder.card
        self._target: Optional[str] = None

    @property
    def target(self) -> str:
        if self._target is None:
            self._target = target_of(self.run('echo "$(< /proc/device-tree/model)"', check=False).strip())
        return self._target

    def let_in(self) -> None:
        """Get root's login, or say how the test is introduced to a box."""
        if self.succeeds("true"):
            return
        try:
            self.run("true", user=self.login.account, timeout=30)
        except (CommandFailed, subprocess.TimeoutExpired):
            raise SystemExit(
                f"{self.host} does not answer to the test's login. Run `run.py card` once and follow what it says."
            ) from None
        self.grant_root()

    def install(self, image: Path, files: Mapping[str, bytes]) -> None:
        """Replace everything on its card with ``image`` and start that."""
        self._runtime.mkdir(parents=True, exist_ok=True)
        self._recorder.stop()
        self.let_in()
        prepared = self._runtime / "card.img"
        try:
            write_card(image, prepared, files)
            write_over_network(self, prepared)
        finally:
            prepared.unlink(missing_ok=True)

    def listen(self) -> None:
        self._recorder.start()
        # It asks its output for the rates once, and only a recorded loopback device has just the one.
        self.run("systemctl restart kalinka-renderer.service")

    def reboot(self) -> None:
        self._recorder.stop()
        super().reboot()
        self.listen()

    def stop(self) -> None:
        self._recorder.stop()
        super().stop()
