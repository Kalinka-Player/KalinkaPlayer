"""Writes an image onto the drive a box is running from, over SSH, so nobody
has to carry its card to a card reader.

What the writing needs, an SSH server included, first moves into memory. Then
the old system's filesystems are shut down, so nothing of it reads the drive or
writes to it while it is replaced.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
import time
from pathlib import Path

from machine import CommandFailed, Machine

logger = logging.getLogger(__name__)

_RAM = "/run/release-test-writer"
_WRITE_TIMEOUT_S = 3600.0
_RECONNECT_TIMEOUT_S = 900.0
_ATTEMPTS = 3

_DRIVE = "lsblk -no PKNAME \"$(findmnt -no SOURCE /)\" | head -n 1"
#: Only the system in memory has this file. It names the drive, which nothing there could find out.
_NOTED_DRIVE = "/release-test-drive"

_MOVE_INTO_MEMORY = f"""
set -eu
ram={_RAM}
mkdir -p $ram
mount -t tmpfs -o mode=755,size=256m tmpfs $ram
mkdir -p $ram/usr/bin $ram/usr/sbin $ram/usr/lib $ram/usr/lib64 $ram/etc/ssh $ram/root/.ssh \\
  $ram/run/sshd $ram/tmp $ram/dev $ram/proc $ram/sys $ram/old
for folder in bin sbin lib lib64; do ln -s usr/$folder $ram/$folder; done

take() {{
  install -D -m 755 "$1" "$ram$(readlink -f "$(dirname "$1")")/$(basename "$1")"
}}
for tool in bash blockdev dd gzip perl pkill sha256sum sleep; do take "$(command -v $tool)"; done
for tool in /usr/sbin/sshd /usr/lib/openssh/sshd-session /usr/lib/openssh/sshd-auth; do
  [ ! -e $tool ] || take $tool
done
find $ram/usr -type f -exec ldd {{}} + 2>/dev/null | grep -o '/[^ :]*\\.so[^ :]*' | sort -u |
  while read -r library; do take "$library"; done

cp /etc/ssh/ssh_host_*_key $ram/etc/ssh/
cp /root/.ssh/authorized_keys $ram/root/.ssh/
chmod 700 $ram/root $ram/root/.ssh
printf 'root:x:0:0::/root:/bin/bash\\nsshd:x:100:65534::/run/sshd:/usr/sbin/nologin\\n' > $ram/etc/passwd
printf 'root:*:20000::::::\\n' > $ram/etc/shadow
printf 'root:x:0:\\nnogroup:x:65534:\\n' > $ram/etc/group
printf 'UsePAM no\\nPermitRootLogin prohibit-password\\nPidFile none\\n' > $ram/etc/ssh/sshd_config
for folder in dev proc sys; do mount --bind /$folder $ram/$folder; done
mount --bind / $ram/old
{_DRIVE} > $ram{_NOTED_DRIVE}
chroot $ram /usr/sbin/sshd -t

systemctl stop 'kalinka*' || true
swapoff -a
umount -a -t vfat
systemctl stop ssh.socket ssh.service
systemd-run --quiet --unit=release-test-writer chroot $ram /usr/sbin/sshd -D -e
"""

_IN_MEMORY = f"[ -e {_NOTED_DRIVE} ]"
#: A connection that broke off can leave a writer waiting, which would still write its last block.
_STOP_WRITING = "while pkill -KILL -x 'dd|gzip|sha256sum'; do sleep 0.2; done"
#: FS_IOC_SHUTDOWN, which writes out what is left first. A filesystem that is only
#: made read-only still saves its superblock when it finds the drive changed.
_SHUT_OLD_ROOT = """perl -e 'open(my $old, "<", "/old") or die $!; my $how = pack("L", 0); ioctl($old, 0x8004587d, $how) or die $!'"""


def write_over_network(machine: Machine, image: Path) -> None:
    """Replace everything on the drive ``machine`` runs from with ``image`` and
    restart it. A drive that does not read back as written is written again, as
    is one whose writing broke off. When this gives up, the box still answers
    from memory, and calling it again goes on from there."""
    size = image.stat().st_size
    in_memory = machine.succeeds(_IN_MEMORY)
    drive = "/dev/" + machine.run(f'echo "$(< {_NOTED_DRIVE})"' if in_memory else _DRIVE).strip()
    room = int(machine.run(f"blockdev --getsize64 {drive}"))
    if room < size:
        raise RuntimeError(f"{image.name} needs {size} bytes, and {drive} of {machine.host} has {room}")
    if not in_memory:
        machine.run("bash -s", input=_MOVE_INTO_MEMORY.encode())
        machine.await_success(_IN_MEMORY, timeout=60, what="the box to answer from memory")
    machine.run(_SHUT_OLD_ROOT)
    _write(machine, image, drive)
    # Nothing on the old system is left to shut down.
    try:
        machine.run("echo b > /proc/sysrq-trigger", timeout=20)
    except (CommandFailed, subprocess.TimeoutExpired):
        pass


def _write(machine: Machine, image: Path, drive: str) -> None:
    """Write ``image`` until ``drive`` reads back as it."""
    wanted = _digest(image)
    read_back = f"dd if={drive} bs=4M iflag=direct,count_bytes count={image.stat().st_size} status=none | sha256sum"
    for _ in range(_ATTEMPTS):
        logger.info("writing %s to %s of %s", image.name, drive, machine.host)
        started = time.monotonic()
        try:
            machine.run(_STOP_WRITING)
            _send(machine, image, drive)
            found = machine.run(read_back, timeout=_WRITE_TIMEOUT_S).split()[0]
        except (CommandFailed, subprocess.TimeoutExpired) as error:
            logger.warning("the writing broke off: %s", error)
            machine.await_success(_IN_MEMORY, timeout=_RECONNECT_TIMEOUT_S, what="the box to answer from memory again")
            continue
        if found == wanted:
            logger.info("written and read back in %.0f s", time.monotonic() - started)
            return
        logger.warning("%s does not read back as it was written", drive)
    raise RuntimeError(
        f"{drive} of {machine.host} was not written in {_ATTEMPTS} attempts. Leave the box switched on and run this stage"
        " again: it answers from memory. If the card never reads back as written, use another one."
    )


def _digest(image: Path) -> str:
    with image.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _send(machine: Machine, image: Path, drive: str) -> None:
    with subprocess.Popen(["gzip", "-1", "-c", str(image)], stdout=subprocess.PIPE) as packed:
        machine.feed(f"set -o pipefail; gzip -dc | dd of={drive} bs=4M iflag=fullblock oflag=direct conv=fsync status=none",
                     packed.stdout, timeout=_WRITE_TIMEOUT_S)
    if packed.returncode:
        raise RuntimeError(f"{image} could not be read")
