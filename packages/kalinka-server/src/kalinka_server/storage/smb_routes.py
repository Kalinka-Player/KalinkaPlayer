"""Open discovered or manually entered SMB and NFS shares for browsing."""

from __future__ import annotations

import asyncio
import subprocess
from typing import Callable

from fastapi import FastAPI, HTTPException, Request

from kalinka_plugin_sdk.datamodel import BrowseItem
from kalinka_plugin_sdk.storage import VolumeDescriptor, VolumeState

from .devices import ANSWER_WAIT_S, DeviceError, NewShare, StorageDevices
from .manager import StorageManager
from .nfs_discovery import NfsDiscovery
from .routes import ROUTE
from .smb import ShareRequest, SmbSession


def _list_shares(login: ShareRequest) -> list[str]:
    # Keep the sign-in out of argv and the environment.
    data = f"username = {login.username or 'guest'}\npassword = {login.password.get_secret_value()}\n"
    result = subprocess.run(
        [
            "smbclient",
            "-g",
            "-L",
            login.host,
            "-p",
            str(login.port),
            "-A",
            "/dev/stdin",
            "--option=client min protocol=SMB2",
        ],
        input=data.encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=8,
        check=False,
    )
    if result.returncode:
        raise PermissionError()
    names = set()
    for line in result.stdout.decode(errors="replace").splitlines():
        kind, _, rest = line.partition("|")
        name = rest.partition("|")[0]
        if kind == "Disk" and name and not name.endswith("$") and not any(c in name for c in "/\\"):
            names.add(name)
    return sorted(names, key=str.casefold)


def register_network_routes(
    app: FastAPI,
    storage: StorageManager,
    devices: StorageDevices,
    discovery: NfsDiscovery,
    available: Callable[[], bool],
    volume_item: Callable[[VolumeDescriptor], BrowseItem],
) -> None:
    """Open a temporary share as a normal Drives volume."""
    listing = asyncio.Semaphore(4)

    def require_enabled() -> None:
        if not available():
            raise HTTPException(404, "Network browsing is unavailable")

    @app.post(f"{ROUTE}/shares/open")
    async def open_nfs(share: NewShare):
        require_enabled()
        try:
            result = await devices.add_share(share, temporary=True)
        except DeviceError as e:
            raise HTTPException(e.status, e.message) from e
        volume = storage.volume(result.id)
        if result.error or volume is None or volume.state != VolumeState.MOUNTED:
            raise HTTPException(503, result.error or "The share is still mounting. Check Drives & shares.")
        return volume_item(volume).model_dump(mode="json")

    async def read_login(request: Request) -> ShareRequest:
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "Send sign-in details as JSON")
        # FastAPI's validation response would repeat the submitted input.
        try:
            return ShareRequest.model_validate_json(await request.body())
        except ValueError:
            raise HTTPException(422, "Check the server, share and sign-in details") from None

    @app.get(f"{ROUTE}/smb")
    async def hosts():
        require_enabled()
        names = {address: info.instance for address, info in discovery.smb_hosts().items()}
        return {"hosts": names, "connected": storage.connected_smb()}

    @app.post(f"{ROUTE}/smb/list")
    async def shares(request: Request):
        login = await read_login(request)
        require_enabled()
        try:
            async with listing:
                names = await asyncio.to_thread(_list_shares, login)
        except PermissionError:
            raise HTTPException(403, "Sign in or enter the share name directly") from None
        except (OSError, subprocess.SubprocessError):
            raise HTTPException(503, "Cannot list shares. Enter the share name directly") from None
        return {"shares": names}

    @app.post(f"{ROUTE}/smb/connect")
    async def connect(request: Request):
        login = await read_login(request)
        if not login.path:
            raise HTTPException(422, "Enter a share name")
        require_enabled()
        try:
            info = discovery.smb_hosts().get(login.host)
            session = await SmbSession.resolve(login, info.server if info else "")
            volume = await storage.open_smb(session, ANSWER_WAIT_S)
        except FileExistsError:
            raise HTTPException(409, "Disconnect the share in Settings before signing in again") from None
        except PermissionError:
            raise HTTPException(403, "Cannot open this share. Check the name and account.") from None
        except OSError:
            raise HTTPException(503, "Could not mount the share. Check the server and try again.") from None
        return volume_item(volume).model_dump(mode="json")
