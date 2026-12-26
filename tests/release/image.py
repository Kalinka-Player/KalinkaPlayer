"""Builds the PC image of a release that is not out, with the release's own
image build: a throwaway machine runs it, sent to the release host like any
streamer, so the build downloads the candidate as it will download the release.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path

from candidate import Candidate
from machine import CARD_SETTINGS, CommandFailed, Hardware, Login, Machine, VirtualMachine, first_boot, write_card
from published import unpack
from release_host import BOX_AUTHORITY, ReleaseHost
from trains import PLAYER_REPO

logger = logging.getLogger(__name__)

_BUILDER = Hardware(memory_mb=6144, cpus=8)
_BUILDER_DISK_GB = 40
_BUILD_TIMEOUT_S = 3600.0
_TOOLS = "debootstrap gpgv fdisk dosfstools e2fsprogs xz-utils binutils dnsmasq-base debian-archive-keyring"
_SOURCE = "/var/tmp/kalinka-source"
_SUPERVISOR = "/var/tmp/kalinka-supervisor.deb"
_OUT = "/var/tmp/kalinka-out"
_LOG = "/var/tmp/kalinka-build.log"


def build_image(candidate: Candidate, checkout: Path, host: ReleaseHost, builder_image: Path,
                work: Path, login: Login) -> Path:
    """Build the image and return it, unpacked. ``builder_image`` is a
    published PC image: the Debian the builder runs, not what it builds."""
    supervisor = next(candidate.packages.glob("kalinka-supervisor_*.deb"))
    work.mkdir(parents=True, exist_ok=True)
    disk = work / "builder.raw"
    builder = VirtualMachine(disk, login, work / "builder", _BUILDER)
    try:
        write_card(builder_image, disk, _BUILDER_DISK_GB, {CARD_SETTINGS: login.card_settings().encode()})
        first_boot(builder)
        host.take_over(builder)
        _use_own_resolver(builder)
        builder.run(f"apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {_TOOLS}",
                    timeout=900)
        with tempfile.TemporaryDirectory(dir=work) as source:
            archive = subprocess.run(["git", "-C", str(checkout), "archive", candidate.commits[PLAYER_REPO]],
                                     check=True, stdout=subprocess.PIPE).stdout
            subprocess.run(["tar", "-C", source, "-xf", "-"], input=archive, check=True)
            builder.upload(Path(source), _SOURCE)
        builder.write(_SUPERVISOR, supervisor.read_bytes())
        logger.info("building the image")
        run_logged(
            builder,
            f"SUPERVISOR_DEB={_SUPERVISOR} OUT_DIR={_OUT} XZ_LEVEL=-0 IMAGE_BUILD_CA={BOX_AUTHORITY}"
            f" {_SOURCE}/packages/kalinka-image/build-image.sh amd64",
            work / "build.log",
        )
        name = builder.run(f"cd {_OUT} && ls *.img.xz").strip()
        builder.download(f"{_OUT}/{name}", work / name)
    finally:
        builder.stop()
        disk.unlink(missing_ok=True)
    image = unpack(work / name)
    logger.info("built %s", name)
    return image


def run_logged(builder: Machine, command: str, log: Path) -> None:
    """Run the build, and bring what it printed back to ``log`` however it ends."""
    failure = None
    try:
        builder.run(f"{command} > {_LOG} 2>&1", timeout=_BUILD_TIMEOUT_S)
    except (CommandFailed, subprocess.TimeoutExpired) as error:
        failure = error
    builder.download(_LOG, log)
    if failure is not None:
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-25:])
        raise RuntimeError(f"the image build failed; see {log}\n{tail}") from failure


def _use_own_resolver(builder: VirtualMachine) -> None:
    """The build's chroot has a hosts file of its own but asks the builder's
    name server, so the builder needs one that knows the release host."""
    builder.write("/etc/NetworkManager/conf.d/release-test.conf", b"[main]\ndns=none\n")
    builder.run(
        "upstream=$(awk '/^nameserver/ {print $2; exit}' /etc/resolv.conf);"
        " systemctl reload NetworkManager;"
        " systemd-run --unit=release-test-dns --collect"
        " dnsmasq --keep-in-foreground --no-resolv --server=$upstream --listen-address=127.0.0.1 --bind-interfaces;"
        " rm -f /etc/resolv.conf; echo 'nameserver 127.0.0.1' > /etc/resolv.conf;"
        " for i in $(seq 20); do getent ahostsv4 deb.debian.org > /dev/null && exit 0; sleep 0.5; done; exit 1"
    )
