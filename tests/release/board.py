"""A Raspberry Pi set aside for this test, with nobody near it."""

from __future__ import annotations

import ipaddress
import logging
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Collection, Iterable, Iterator, Mapping, Optional

from flash import write_over_network
from machine import SERVER_PORT, CommandFailed, Login, Machine, write_card
from sound import LOOPBACK, LoopbackRecorder

logger = logging.getLogger(__name__)

#: The name :meth:`Login.card_settings` gives a box, as the network knows it.
DEFAULT_ADDRESS = "kalinka-test.local"
_APART = "kalinka-release-test-apart.service"
#: Where someone's network can be, also behind a router.
_PRIVATE = ("10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16")
_TARGETS = {
    r"Raspberry Pi (Compute Module )?5": "rpi5-arm64",
    r"Raspberry Pi (Compute Module )?[34]|Raspberry Pi Zero 2": "rpi234-arm64",
}


def apart_unit(networks: Iterable[str], allowed: Iterable[str]) -> str:
    """A unit that has the box reach nobody in ``networks`` but ``allowed``,
    from before its network is up until it is stopped. IPv6 goes altogether."""
    rules = [f"-4 rule %s to {address} lookup main priority 100" for address in allowed]
    rules += [f"-4 rule %s to {network} unreachable priority 101" for network in networks]
    rules.append("-6 rule %s unreachable priority 101")
    # Left over from a start before, a rule would be there twice.
    start = "".join(f"ExecStart=-/usr/sbin/ip {rule % 'del'}\nExecStart=/usr/sbin/ip {rule % 'add'}\n" for rule in rules)
    stop = "".join(f"ExecStop=-/usr/sbin/ip {rule % 'del'}\n" for rule in rules)
    return (
        "[Unit]\nDescription=Keep this box apart from others during the release test\nDefaultDependencies=no\n"
        "Before=network-pre.target\nWants=network-pre.target\n\n"
        f"[Service]\nType=oneshot\nRemainAfterExit=yes\n{start}{stop}\n[Install]\nWantedBy=multi-user.target\n"
    )


def strangers_in(networks: Iterable[str], known: Collection[str]) -> list[str]:
    """An address in each of ``networks`` that is none of ``known``."""
    hosts = (map(str, ipaddress.ip_network(network, strict=False).hosts()) for network in networks)
    return [found for addresses in hosts if (found := next((a for a in addresses if a not in known), None))]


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

    @contextmanager
    def apart(self) -> Iterator[None]:
        """Someone's own streamer may be on this network. Every renderer
        connects to every server it finds, and a server upgrades them all
        before itself. The block is not entered unless they are out of reach."""
        here = self.run("echo ${SSH_CONNECTION%% *}").strip()
        if ":" in here:
            raise SystemExit(f"{self.host} is reached over IPv6: name it by its IPv4 address")
        on_link = self.run("ip -4 route show table all type unicast scope link | cut -d' ' -f1").split()
        if not on_link or "default" in on_link:
            raise SystemExit(f"{self.host} is on no network this test knows how to keep it apart from")
        networks = sorted({*on_link, *_PRIVATE})
        routers = self.run("ip -4 route show default | sed -n 's/.* via \\([0-9.]*\\).*/\\1/p'").split()
        resolvers = self.run("sed -n 's/^nameserver \\([0-9.]*\\)$/\\1/p' /etc/resolv.conf").split()
        allowed = sorted({here, *routers, *resolvers})
        try:
            self.write(f"/etc/systemd/system/{_APART}", apart_unit(networks, allowed).encode())
            self.run(f"systemctl daemon-reload && systemctl enable --now {_APART}")
            reached = self._reached(networks, allowed)
            if reached:
                raise SystemExit(f"{self.host} could not be kept apart from others: it still reaches {', '.join(reached)}")
            # What was connected before would stay so.
            self.run("systemctl restart kalinka-renderer.service")
            yield
        finally:
            self.run(f"systemctl disable --now {_APART}; rm -f /etc/systemd/system/{_APART}; systemctl daemon-reload",
                     check=False)

    def _reached(self, networks: Iterable[str], allowed: Collection[str]) -> list[str]:
        """Which others the box still has a way to, by its own routing."""
        own = self.run("ip -4 -o address show | awk '{print $4}' | cut -d/ -f1").split()
        neighbours = self.run("ip -4 neighbour show | cut -d' ' -f1").split()
        known = {*allowed, *own}
        others = sorted({*strangers_in(networks, known), *neighbours} - known)
        # The first has to work, or that the rest do not would mean nothing.
        return self.run(
            f"set -e; for a in {' '.join(allowed)}; do ip -4 route get $a > /dev/null; done; set +e\n"
            f"for a in {' '.join(others)}; do ip -4 route get $a > /dev/null 2>&1 && echo $a; done\n"
            "for i in $(ls /sys/class/net); do ip -6 route get fe80::1 oif $i > /dev/null 2>&1 && echo fe80::1%$i; done\n"
            "true"
        ).split()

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
