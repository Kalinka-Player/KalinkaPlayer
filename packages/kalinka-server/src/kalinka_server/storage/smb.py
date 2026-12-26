"""SMB sign-ins belong to one temporary mount, across library reloads."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass, field
from typing import Literal, Optional, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from kalinka_plugin_sdk.storage import LibraryAdopter, LocationStatus, SourcesChange, StorageLocation


class SmbSelection(Protocol):
    """A library folder identified independently of its mount or account."""

    async def location_status(self, location: StorageLocation) -> LocationStatus: ...

    async def release_location(self, location: StorageLocation) -> Optional[SourcesChange]: ...

    async def adopt_smb(self, username: str, password: str) -> Optional[SourcesChange]: ...


@runtime_checkable
class SmbLibrary(Protocol):
    """The bundled library can take over a folder using its own native client."""

    def smb_folder(self, host: str, port: int, path: str) -> SmbSelection: ...


def temporary_smb(volume_id: str) -> bool:
    return re.fullmatch(r"smb-[0-9a-f]{32}", volume_id) is not None


class ShareRequest(BaseModel):
    """Credentials stay out of volume descriptors and mount request files."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True, frozen=True)

    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=445, ge=1, le=65535)
    path: str = Field(default="", max_length=1024)
    mode: Literal["guest", "account"]
    username: str = Field(default="", max_length=256, repr=False)
    password: SecretStr = Field(default_factory=lambda: SecretStr(""), repr=False, max_length=512)

    @field_validator("host")
    @classmethod
    def _host(cls, host: str) -> str:
        if ":" in host and "%" not in host:
            if host.startswith("[") and host.endswith("]"):
                host = host[1:-1]
            return str(ipaddress.IPv6Address(host))
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host):
            raise ValueError("Invalid server")
        return host.lower()

    @field_validator("path")
    @classmethod
    def _path(cls, path: str) -> str:
        path = path.replace("\\", "/").strip("/")
        if path and (
            "," in path or any(part.strip() != part or part in ("", ".", "..") for part in path.split("/"))
        ):
            raise ValueError("Invalid folder")
        return path

    @model_validator(mode="after")
    def _valid(self) -> ShareRequest:
        password = self.password.get_secret_value()
        if any(c in field for field in (self.username, password, self.path) for c in "\r\n\0"):
            raise ValueError("Invalid character")
        if self.mode == "guest" and (self.username or password):
            raise ValueError("Unexpected account")
        if self.mode == "account" and not self.username.strip():
            raise ValueError("No account")
        return self

    @property
    def server(self) -> str:
        return f"[{self.host}]" if ":" in self.host else self.host

    @property
    def source(self) -> str:
        return f"//{self.server}/{self.path}"

    @property
    def address(self) -> str:
        port = "" if self.port == 445 else f":{self.port}"
        return f"smb://{self.server}{port}/{self.path}"


async def _server_ip(host: str, port: int) -> str:
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass

    try:
        answers = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), 5.0
        )
    except UnicodeError:
        raise OSError("Invalid SMB server name") from None
    # My Library's host picker prefers IPv4 on a dual-stack NAS.
    for family in (socket.AF_INET, socket.AF_INET6):
        for kind, _, _, _, address in answers:
            if kind == family and (len(address) == 2 or not address[3]):
                return str(ipaddress.ip_address(address[0]))
    raise OSError("No usable address for the SMB server")


@dataclass(frozen=True)
class SmbSession:
    """Pin the mount and native library to the same server for this sign-in."""

    endpoint: ShareRequest = field(repr=False)
    hostname: str

    @classmethod
    async def resolve(cls, login: ShareRequest, announced_name: str = "") -> SmbSession:
        ip = await _server_ip(login.host, login.port)
        name = login.host if login.host != ip else announced_name
        return cls(login.model_copy(update={"host": ip}), name)

    def for_library(self, library: SmbLibrary, location: StorageLocation) -> LibraryAdopter:
        path = "/".join(filter(None, (self.endpoint.path, location.subpath)))
        folder = library.smb_folder(self.endpoint.host, self.endpoint.port, path)
        # A source saved by name must remain recognizable without rewriting its track paths.
        named = library.smb_folder(self.hostname, self.endpoint.port, path) if self.hostname else None
        return _MountedFolder(folder, self.endpoint, named)


@dataclass(frozen=True)
class _MountedFolder:
    """Only an explicit adoption hands the mount login to the native client."""

    folder: SmbSelection
    login: ShareRequest = field(repr=False)
    named: Optional[SmbSelection]

    async def location_status(self, location: StorageLocation) -> LocationStatus:
        status = await self.folder.location_status(location)
        if self.named is not None and not status.removable:
            previous = await self.named.location_status(location)
            if previous.removable or not status.holds:
                return previous
        return status

    async def release_location(self, location: StorageLocation) -> Optional[SourcesChange]:
        change = await self.folder.release_location(location)
        if change is None and self.named is not None:
            return await self.named.release_location(location)
        return change

    async def adopt_location(self, location: StorageLocation) -> Optional[SourcesChange]:
        return await self.folder.adopt_smb(self.login.username, self.login.password.get_secret_value())
