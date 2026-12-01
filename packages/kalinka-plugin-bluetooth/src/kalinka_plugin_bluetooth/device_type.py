"""Classic Bluetooth device types and the socket-activated controller helper.

The Debian package also installs this file standalone for the system Python.
"""

import asyncio
from enum import StrEnum
from pathlib import Path
import re
import subprocess
import sys


class DeviceType(StrEnum):
    LOUDSPEAKERS = "Loudspeakers"
    HEADPHONES = "Headphones"

    @property
    def device_class(self) -> int:
        return {self.LOUDSPEAKERS: 0x0414, self.HEADPHONES: 0x0418}[self]


# Bits 2–12 identify the minor and major device classes. BlueZ manages the
# service bits independently as audio and other profiles register.
DEVICE_CLASS_MASK = 0x1FFC
SOCKET_NAME = "kalinka-bluetooth-device-type.sock"


async def set_device_type(socket_path: Path, adapter: str, device_type: DeviceType):
    async with asyncio.timeout(2):
        reader, writer = await asyncio.open_unix_connection(socket_path)
        try:
            writer.write(f"{adapter} {device_type.value}\n".encode("ascii"))
            await writer.drain()
            if await reader.readline() != b"OK\n":
                raise OSError("Bluetooth controller rejected the device type")
        finally:
            writer.close()
            await writer.wait_closed()


def apply_request(request: bytes):
    match = re.fullmatch(rb"hci([0-9]{1,5}) ([A-Za-z]+)\n", request)
    if not match or int(match[1]) >= 0xFFFF:
        raise ValueError("Invalid controller or device type")
    index = int(match[1])
    device_class = DeviceType(match[2].decode("ascii")).device_class
    # btmgmt takes decimal major and already-shifted minor class bytes.
    subprocess.run(
        [
            "/usr/bin/btmgmt",
            "-i",
            str(index),
            "class",
            str(device_class >> 8),
            str(device_class & 0xFF),
        ],
        # btmgmt attaches stdin to epoll even for a command passed on argv.
        # An empty pipe works there and keeps the request socket private.
        input=b"",
        stdout=sys.stderr,
        check=True,
        timeout=1.5,
    )


if __name__ == "__main__":
    try:
        apply_request(sys.stdin.buffer.readline(64))
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        print("ERROR")
        sys.exit(1)
    print("OK")
