"""SMB sign-ins belong to one temporary mount, across library reloads."""

from __future__ import annotations

import ipaddress
import re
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

    def for_library(self, library: SmbLibrary, location: StorageLocation) -> LibraryAdopter:
        path = "/".join(filter(None, (self.path, location.subpath)))
        return _MountedFolder(library.smb_folder(self.host, self.port, path), self)


@dataclass(frozen=True)
class _MountedFolder:
    """Only an explicit adoption hands the mount login to the native client."""

    folder: SmbSelection
    login: ShareRequest = field(repr=False)

    async def location_status(self, location: StorageLocation) -> LocationStatus:
        return await self.folder.location_status(location)

    async def release_location(self, location: StorageLocation) -> Optional[SourcesChange]:
        return await self.folder.release_location(location)

    async def adopt_location(self, location: StorageLocation) -> Optional[SourcesChange]:
        return await self.folder.adopt_smb(self.login.username, self.login.password.get_secret_value())
