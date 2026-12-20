"""Private worker. Supervisor sends the binary key then optional ciphertext on stdin."""

import json
import sys
from pathlib import Path
from typing import BinaryIO

from kalinka_plugin_sdk import paths

from ..device_secrets import DeviceKeyError
from .archive import BackupError, Reader
from .storage import CustomLocation, DamagedData, Installation


def run(
    action: str, box: Installation, source: BinaryIO, output: BinaryIO, progress=None
) -> int:
    if action == "estimate":
        output.write(json.dumps(box.estimate()).encode())
        return 0
    key = source.read(32)
    if action == "verify":
        manifest = Reader(source, key).verify()
        output.write(
            json.dumps(
                dict(
                    name=manifest.name,
                    created=manifest.created,
                    version=manifest.server,
                    mode=manifest.mode,
                    expanded=manifest.total,
                    images=manifest.images,
                )
            ).encode()
        )
    else:
        with box.exclusive():
            if action in ("create", "settings"):
                try:
                    box.create(
                        output,
                        key,
                        "settings" if action == "settings" else "full",
                        progress,
                    )
                except (DeviceKeyError, DamagedData):
                    # Supervisor asks before proceeding without a safety copy.
                    return 3
                except CustomLocation:
                    # Supervisor names the My Library setting that blocks it.
                    return 4
            elif action == "restore":
                box.restore(Reader(source, key))
            else:
                return 1
    output.flush()
    return 0


def main() -> int:
    try:
        return run(
            sys.argv[1],
            Installation(Path(paths.prefix())),
            sys.stdin.buffer,
            sys.stdout.buffer,
            lambda percent: print(percent, file=sys.stderr, flush=True),
        )
    except BackupError:
        return 2
    except Exception:
        # Neither exception details nor settings may reach the journal or browser.
        return 1


if __name__ == "__main__":
    sys.exit(main())
