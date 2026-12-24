"""Install, update and remove catalog plugins through a root helper.

Core writes a request naming a catalog release, or an installed package, and
fires a trigger. Where the box has kalinka-plugins.service, that runs
:func:`apply` as root beside a running Core — which unloads the plugin when
the helper is about to replace its files, and loads what the helper
installed — so the server keeps playing from everything else. Where it has
only kalinka-restart.service, or where the helper finds that the release
cannot be taken into a running process, the helper stops Core, installs with
apt and starts Core again, as it always did.

Core hands the helper one operation at a time and queues the rest, kept
on disk so a queue outlives the restart one of them needs.

Either way the helper fetches the catalog itself, downloads the release's
package, checks the digest the catalog pins and installs it with apt, or
removes the package. Root never acts on a URL, a digest or a free-form
package name chosen by Core: an install or update is only ever a catalog
release and a removal only ever an installed kalinka-plugin-* package.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from importlib import metadata
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import TYPE_CHECKING, Callable, Iterator, Literal, Optional
from urllib.parse import urljoin, urlsplit
import zipfile

import httpx
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool

from kalinka_plugin_sdk import paths

from ..logging_setup import make_handler
from ..runtime_constraints import constraints_path
from ..tasks import detach
from ..update_check import (
    deb_is_newer,
    forget_live_plugin_operation,
    installed_package_version,
    live_plugin_operation_pending,
    request_live_plugin_operation,
    request_restart,
    restart_pending,
)
from .apt_unmet import candidate, needs, unmet_dependencies
from .catalog import PublicCatalog
from .compatibility import CatalogCompatibility
from .payload import SHA256

if TYPE_CHECKING:
    from ..plugin_lifecycle import PluginLifecycle

logger = logging.getLogger("plugin_operations")

REQUEST_FILE = "plugin-request.json"
RESULT_FILE = "plugin-operation.json"
QUEUE_FILE = "plugin-queue.json"
RESULTS_KEPT = 20
ACK_FILE = "plugin-unload-ack"
RESTART_DROPIN = "/etc/systemd/system/kalinka-restart.service.d/plugins.conf"
RESTART_PATH_UNIT = "/etc/systemd/system/kalinka-restart.path"
LIVE_PATH_UNIT = "/etc/systemd/system/kalinka-plugins.path"
LIVE_SERVICE_UNIT = "/etc/systemd/system/kalinka-plugins.service"
# While it exists, the server package's dpkg trigger leaves Core running.
LIVE_MARKER = "/run/kalinka/plugin-live-operation"
STALE_REQUEST_SECONDS = 15 * 60
ACK_TIMEOUT_S = 60.0
FOLLOW_DEADLINE_S = 15 * 60
ABANDONED = "The update did not finish. Restart the server to bring it back."
EXPIRED = "The request expired before the server carried it out. Try again."
POLL_INTERVAL_S = 1.0
KEEPALIVE_S = 5.0
MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
MAX_REDIRECTS = 5
SCRATCH_DIR = "/var/tmp"
CORE_UNIT = "kalinka.service"
APT = ["apt-get", "-o", "DPkg::Lock::Timeout=300"]
DOWNLOAD_ONLY = "--download-only"
CHECK_CONNECTION = "Check the streamer's internet connection and try again."
EXTENSION_SUFFIXES = (".so", ".pyd")
# The steps an operation moves through, as the app shows them; Core's own
# are `preparing` for an uninstall and `loading`.
STEPS: dict[str, tuple[str, ...]] = {
    "install": (
        "downloading",
        "checking",
        "installing_package",
        "installing_environment",
        "loading",
    ),
    "update": (
        "downloading",
        "checking",
        "preparing",
        "installing_package",
        "installing_environment",
        "loading",
    ),
    "uninstall": ("preparing", "checking", "removing_package"),
}
# A plugin install may neither replace nor remove what Kalinka itself runs on.
PROTECTED_PACKAGES = frozenset(
    {
        "kalinka-server",
        "kalinka-plugin-sdk",
        "kalinka-renderer",
        "kalinka-supervisor",
        "kalinka-transcoder",
        "kalinka-web",
        "kalinka-kiosk",
    }
)

Action = Literal["install", "update", "uninstall"]
OPERATION_ID = r"^[0-9a-f]{32}$"


class OperationRequest(BaseModel):
    """What Core asks root to do. The helper trusts nothing else about it."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1] = 1
    action: Action
    plugin_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,79}$")
    distribution: str = Field(
        pattern=r"^kalinka-plugin-[a-z0-9][a-z0-9-]*$", max_length=100
    )
    version: str | None = Field(default=None, min_length=1, max_length=100)
    artifact_sha256: SHA256 | None = None
    requested_at: str
    # Set when it is queued, so a client can follow it from then on.
    operation_id: str | None = Field(default=None, pattern=OPERATION_ID)

    @model_validator(mode="after")
    def check_identity(self) -> OperationRequest:
        if self.distribution == "kalinka-plugin-sdk":
            raise ValueError("The SDK is part of the server")
        if self.action != "uninstall" and (
            self.version is None or self.artifact_sha256 is None
        ):
            raise ValueError("An install names a release and its package digest")
        return self

    def fresh(self, now: float) -> bool:
        """Whether it was made less than STALE_REQUEST_SECONDS before ``now``,
        a Unix time, and not after it."""
        try:
            made = datetime.fromisoformat(self.requested_at)
        except ValueError:
            return False
        if made.tzinfo is None:
            return False
        return 0 <= now - made.timestamp() < STALE_REQUEST_SECONDS

    @property
    def record_id(self) -> str:
        return self.operation_id or self.requested_at


@dataclass(frozen=True)
class Candidate:
    """The release the preflight would install, with its Debian version."""

    version: str
    artifact_sha256: str
    package_version: str


class Refusal(Exception):
    """Why a request was not accepted, in the shape the route answers with."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class Failure(Exception):
    """The helper could not complete the operation; the text is what it records."""


def installation_supported() -> bool:
    """True when kalinka-restart.service runs the helper on this installation."""
    return (
        paths.prefix() == "/"
        and os.path.isfile(RESTART_DROPIN)
        and os.path.isfile(RESTART_PATH_UNIT)
    )


def live_installation_supported() -> bool:
    """True when kalinka-plugins.service runs the helper beside a running Core."""
    return (
        installation_supported()
        and os.path.isfile(LIVE_PATH_UNIT)
        and os.path.isfile(LIVE_SERVICE_UNIT)
    )


def _write_json(path: Path, data: dict, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, indent=2)
            os.fchmod(stream.fileno(), mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _record_of(request: Optional[OperationRequest], now: float) -> dict:
    """A fresh running record of ``request``; of nothing, when the request
    could not be read."""
    return {
        "schema_version": 2,
        "id": request.record_id if request else None,
        "action": request.action if request else None,
        "plugin_id": request.plugin_id if request else None,
        "distribution": request.distribution if request else None,
        "version": request.version if request else None,
        "status": "running",
        "step": None,
        "step_index": 0,
        "step_count": len(STEPS[request.action]) if request else 0,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "error": None,
    }


def _ended(entry: dict, status: str, error: Optional[str], now: float) -> dict:
    """The record of a queued operation that ended before it reached the helper."""
    return {
        "schema_version": 2,
        "id": entry["id"],
        "action": entry["action"],
        "plugin_id": entry["plugin_id"],
        "distribution": entry.get("distribution"),
        "version": entry.get("version"),
        "status": status,
        "step": None,
        "step_index": 0,
        "step_count": len(STEPS[entry["action"]]),
        "started_at": now,
        "updated_at": now,
        "finished_at": now,
        "error": error,
    }


def _queued_entry(value) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("id"), str)
        and re.fullmatch(OPERATION_ID, value["id"]) is not None
        and isinstance(value.get("action"), str)
        and value["action"] in STEPS
        and isinstance(value.get("plugin_id"), str)
    )


class _Record:
    """The operation's record as the app follows it, written as it moves.

    World-readable: Core reports it, and overlays its own steps on it.
    """

    def __init__(self, path: Path, data: dict, clock: Callable[[], float] = time.time):
        self._path = path
        self._clock = clock
        self.data = data
        self._write()

    @property
    def directory(self) -> Path:
        return self._path.parent

    def step(self, name: str) -> None:
        steps = STEPS[self.data["action"]]
        self.data.update(step=name, step_index=steps.index(name) + 1)
        self._write()

    def touch(self) -> None:
        """A long step is alive: written now and then, so Core can tell it
        from a helper that died."""
        if self._clock() - self.data["updated_at"] >= KEEPALIVE_S:
            self._write()

    @contextmanager
    def kept_alive(self) -> Iterator[None]:
        """Touches the record while the body blocks, which must not write it."""
        done = threading.Event()

        def tick() -> None:
            while not done.wait(KEEPALIVE_S):
                self.touch()

        ticker = threading.Thread(target=tick, daemon=True)
        ticker.start()
        try:
            yield
        finally:
            done.set()
            ticker.join()

    def restarting(self) -> None:
        self.data["status"] = "restarting"
        self._write()

    def finish(self, status: str, error: Optional[str] = None) -> None:
        self.data.update(status=status, error=error, finished_at=self._clock())
        self._write()

    def _write(self) -> None:
        self.data["updated_at"] = self._clock()
        _write_json(self._path, self.data, 0o644)


def _reason_text(reason: dict) -> str:
    extra = ", ".join(
        f"{key} {value}" for key, value in reason.items() if key != "code"
    )
    return reason["code"] + (f" ({extra})" if extra else "")


class PluginOperations:
    """Turns a client's install, update or uninstall into a request for the
    root helper, and lists the updates it would carry out.

    Every check runs against Core's own cached catalog and its metadata
    preflight; the helper repeats what matters for trust from its own fetch.
    One request goes to the helper at a time; one asked for meanwhile, or
    while the server restarts, waits in the queue for its turn. Where the box
    runs the helper beside Core, the request is followed here: the plugin is
    unloaded when the helper is about to replace its files, and loaded again
    from what it installed. Elsewhere accepting a request restarts the server.
    """

    def __init__(
        self,
        catalog: PublicCatalog,
        compatibility: CatalogCompatibility,
        renderers: Callable[[], tuple[dict, ...]] = lambda: (),
        *,
        state_dir: Callable[[], str] = paths.state_dir,
        supported: Callable[[], bool] = installation_supported,
        live_supported: Callable[[], bool] = live_installation_supported,
        lifecycle: Callable[[], Optional["PluginLifecycle"]] = lambda: None,
        package_version: Callable[[str], str | None] = installed_package_version,
        newer: Callable[[str, str], bool] = deb_is_newer,
        restart: Callable[[], None] = request_restart,
        restarting: Callable[[], bool] = restart_pending,
        live_trigger: Callable[[], None] = request_live_plugin_operation,
        live_pending: Callable[[], bool] = live_plugin_operation_pending,
        live_forget: Callable[[], None] = forget_live_plugin_operation,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        poll_s: float = POLL_INTERVAL_S,
        deadline_s: float = FOLLOW_DEADLINE_S,
        new_id: Callable[[], str] = lambda: uuid.uuid4().hex,
    ):
        self._catalog = catalog
        self._compatibility = compatibility
        self._renderers = renderers
        self._state_dir = state_dir
        self._supported = supported
        self._live_supported = live_supported
        self._lifecycle = lifecycle
        self._package_version = package_version
        self._newer = newer
        self._restart = restart
        self._restarting = restarting
        self._live_trigger = live_trigger
        self._live_pending = live_pending
        self._live_forget = live_forget
        self._clock = clock
        self._poll_s = poll_s
        self._deadline_s = deadline_s
        self._new_id = new_id
        self._submitting = threading.Lock()
        # A live request unloads and records before its pending check.
        self._lock = asyncio.Lock()
        # Core's part of the operation in flight, or the last one's end.
        self._core: Optional[dict] = None
        self._accepted: dict = {}
        self._following: Optional[asyncio.Task] = None
        self._queue: list[dict] = []
        self._results: list[dict] = []
        self._load_queue()
        self._draining: Optional[asyncio.Task] = None

    def capabilities(self) -> dict:
        """An update is only worth reporting where it can also be applied."""
        supported = self._supported()
        return {
            "installation": supported,
            "update_checks": supported,
            "live_installation": supported and self._live_supported(),
            "operation_queue": supported,
        }

    def queue(self) -> list[dict]:
        """What waits its turn, next first."""
        return [dict(entry) for entry in self._queue]

    def results(self) -> list[dict]:
        """How the latest operations ended, oldest first."""
        results = [dict(record) for record in self._results]
        last = self.operation()
        if _finished(last) and all(r.get("id") != last["id"] for r in results):
            results.append(last)
        return results[-RESULTS_KEPT:]

    def resume(self) -> None:
        """Carry on with what was queued before the server stopped."""
        if self._queue:
            self._drain_soon()

    async def updates(self) -> dict:
        """Newer compatible releases of the plugin packages dpkg has installed."""
        unavailable = {
            "status": "unavailable",
            "updates": [],
            "automatic_updates_enabled": False,
        }
        if not self._supported():
            return unavailable | {"reason": "installer_unavailable"}
        snapshot = self._catalog.snapshot()
        if snapshot["status"] not in {"available", "stale"}:
            return unavailable | {"reason": "catalog_unavailable"}
        annotated = await run_in_threadpool(
            self._compatibility.annotate, snapshot, self._renderers()
        )
        updates = []
        for plugin in annotated["plugins"]:
            candidate = _candidate(plugin)
            if candidate is None:
                continue
            installed = await run_in_threadpool(
                self._package_version, plugin["distribution"]
            )
            if installed is not None and self._newer(
                candidate.package_version, installed
            ):
                updates.append(
                    {
                        "plugin_id": plugin["id"],
                        "distribution": plugin["distribution"],
                        "version": candidate.version,
                        "installed_version": installed,
                    }
                )
        return {
            "status": "available",
            "catalog_revision": snapshot["revision"],
            "last_successful_check": snapshot["last_successful_check"],
            "updates": updates,
            "automatic_updates_enabled": False,
        }

    def last_result(self) -> dict | None:
        """The record of the most recent operation, if any."""
        record = self.operation()
        return None if record["status"] == "idle" else record

    def operation(self) -> dict:
        """The operation in flight or the last one, as the app follows it:
        the helper's record with Core's own steps laid over it, or
        ``{"status": "idle"}`` when none ever ran."""
        helper = self._helper_record()
        core = self._core
        if core is None:
            return helper or {"status": "idle"}
        if helper is None or helper.get("id") != core["id"]:
            return core
        if core["status"] == "restarting":
            return helper
        # Core's steps come after the helper's, and its verdict is final once
        # it has given one — a helper that stood still is still "running".
        if helper.get("status") == "ok" or core["status"] != "running":
            return helper | core
        return helper

    def _helper_record(self) -> dict | None:
        try:
            data = json.loads((Path(self._state_dir()) / RESULT_FILE).read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def request(self, action: Action, plugin_id: str) -> dict:
        """Start the operation, or queue it behind the one under way.

        Asked again for one already queued or under way, it answers with
        that one rather than queueing it twice.
        """
        if (same := self._listed(action, plugin_id)) is not None:
            return same
        request, accepted = await self._prepare(action, plugin_id, self._new_id())
        async with self._lock:
            if (same := self._listed(action, plugin_id)) is not None:
                return same
            if self._queue or self._busy():
                entry = {k: v for k, v in accepted.items() if k != "operation"}
                self._queue.append(
                    entry | {"action": action, "queued_at": self._clock().timestamp()}
                )
                self._save_queue()
                self._drain_soon()
                return accepted | {"status": "queued", "position": len(self._queue)}
            status = await self._start(request, accepted)
        return accepted | {"status": status}

    async def update_all(self, plugin_ids: Optional[list[str]] = None) -> dict:
        """Update the plugins named, or every one with a newer release: the
        first starts, the rest queue behind it."""
        if plugin_ids is None:
            listing = await self.updates()
            if listing["status"] != "available":
                raise self._unavailable(listing["reason"])
            plugin_ids = [update["plugin_id"] for update in listing["updates"]]
        operations, refused = [], []
        for plugin_id in dict.fromkeys(plugin_ids):
            try:
                operations.append(await self.request("update", plugin_id))
            except Refusal as refusal:
                refused.append(
                    {"plugin_id": plugin_id, "code": refusal.code, "message": refusal.message}
                )
            except Exception:  # noqa: BLE001 — those already accepted must still be reported
                logger.exception("Could not update %s", plugin_id)
                refused.append(
                    {
                        "plugin_id": plugin_id,
                        "code": "failed",
                        "message": "The server could not start it.",
                    }
                )
        return {"operations": operations, "refused": refused}

    def _listed(self, action: Action, plugin_id: str) -> Optional[dict]:
        """The operation on ``plugin_id`` already queued or followed, as its
        acceptance said; a different one on it is refused."""
        for position, entry in enumerate(self._queue, start=1):
            if entry["plugin_id"] == plugin_id:
                if entry["action"] != action:
                    raise Refusal(
                        409,
                        "operation_in_progress",
                        f"The server is already set to {entry['action']} {plugin_id}.",
                    )
                listed = {k: v for k, v in entry.items() if k not in ("action", "queued_at")}
                return listed | {"operation": action, "status": "queued", "position": position}
        core = self._core
        if core is not None and core["plugin_id"] == plugin_id and self._under_way(core):
            if core["action"] != action:
                raise Refusal(
                    409,
                    "operation_in_progress",
                    f"The server is already working to {core['action']} {plugin_id}.",
                )
            status = "restarting" if core["status"] == "restarting" else "applying"
            return self._accepted | {"status": status}
        return None

    def _under_way(self, core: dict) -> bool:
        """Whether Core follows ``core`` still, or its request still waits
        for the restart that carries it out."""
        if self._following is not None and not self._following.done():
            return True
        pending = self._pending(Path(self._state_dir()) / REQUEST_FILE)
        return pending is not None and pending.record_id == core["id"]

    @staticmethod
    def _unavailable(reason: str) -> Refusal:
        if reason == "installer_unavailable":
            return Refusal(
                503,
                "installer_unavailable",
                "This server cannot install or remove plugins: it is not "
                "managed by the Debian package's restart service.",
            )
        return Refusal(
            503,
            "catalog_unavailable",
            "The plugin catalog is not available yet. Try again shortly.",
        )

    async def _prepare(
        self, action: Action, plugin_id: str, operation_id: str
    ) -> tuple[OperationRequest, dict]:
        """The request for the helper, checked against the catalog and what
        is installed now, and what accepting it answers with."""
        if not self._supported():
            raise self._unavailable("installer_unavailable")
        snapshot = self._catalog.snapshot()
        if snapshot["status"] not in {"available", "stale"}:
            raise self._unavailable("catalog_unavailable")
        plugin = _plugin(snapshot, plugin_id)
        if plugin is None:
            raise Refusal(404, "unknown_plugin", "The catalog lists no such plugin.")
        if plugin["delivery"] != "independent":
            raise Refusal(
                409,
                "bundle_managed",
                f"{plugin['name']} is part of the server bundle: it is installed "
                "and updated together with the server.",
            )
        distribution = plugin["distribution"]
        installed = await run_in_threadpool(self._package_version, distribution)
        if action == "install" and installed is not None:
            raise Refusal(
                409,
                "already_installed",
                f"{plugin['name']} {installed} is already installed.",
            )
        if action != "install" and installed is None:
            raise Refusal(
                409,
                "not_installed",
                f"{plugin['name']} is not installed as a package on this server.",
            )
        candidate = None
        if action != "uninstall":
            plugin = await run_in_threadpool(self._evaluate, snapshot, plugin_id)
            candidate = _candidate(plugin)
            if candidate is None:
                raise Refusal(409, "incompatible", _incompatible(plugin))
            if action == "update" and not self._newer(
                candidate.package_version, installed
            ):
                raise Refusal(
                    409,
                    "up_to_date",
                    f"{plugin['name']} {installed} is the newest release that "
                    "meets this server's requirements.",
                )
        try:
            request = OperationRequest(
                action=action,
                plugin_id=plugin_id,
                distribution=distribution,
                version=candidate.version if candidate else None,
                artifact_sha256=candidate.artifact_sha256 if candidate else None,
                requested_at=self._clock().isoformat(),
                operation_id=operation_id,
            )
        except ValueError:
            raise Refusal(
                409,
                "unsupported_package",
                f"{plugin['name']} is not packaged as a Kalinka plugin.",
            ) from None
        return request, {
            "id": operation_id,
            "operation": action,
            "plugin_id": plugin_id,
            "distribution": distribution,
            "version": candidate.version if candidate else installed,
            "installed_version": installed,
        }

    async def _start(self, request: OperationRequest, accepted: dict) -> str:
        """Hand the request to the helper; how the server carries it out."""
        # The helper writes its record afresh: keep how the last one ended.
        self._remember(self._helper_record())
        self._accepted = accepted
        lifecycle = self._lifecycle() if self._live_supported() else None
        if lifecycle is None:
            await run_in_threadpool(self._submit, request, live=False)
            self._core = _record_of(request, self._clock().timestamp()) | {
                "status": "restarting"
            }
            return "restarting"
        await self._submit_live(request, lifecycle)
        return "applying"

    async def _submit_live(
        self, request: OperationRequest, lifecycle: "PluginLifecycle"
    ) -> None:
        """Hand the request to the helper beside a running Core and follow it.

        A removal has nothing to download, so the plugin is unloaded before
        the request goes; an update keeps playing until the helper has the
        package in hand and asks.
        """
        if self._in_flight():
            raise _still_applying()
        core = _record_of(request, self._clock().timestamp())
        self._core = core
        try:
            if request.action == "uninstall":
                core.update(step="preparing", step_index=1)
                await lifecycle.unload(request.plugin_id, gone=True)
            await run_in_threadpool(self._submit, request, live=True)
        except Exception:
            # Nothing follows a request that never went: the record would stay "running".
            self._core = None
            if request.action == "uninstall":
                await self._reload(lifecycle, request.plugin_id, purge=False)
            raise
        self._following = detach(self._follow(request, lifecycle, core))

    def _drain_soon(self) -> None:
        if self._draining is None or self._draining.done():
            self._draining = detach(self._drain())

    async def _drain(self) -> None:
        """Work through the queue, one operation after another.

        Each is checked again as it comes up: what ran before it may have
        changed what it does. Once the server has restarted, the catalog is
        waited for — for as long as the helper is given to answer.
        """
        free = time.monotonic()
        while True:
            await asyncio.sleep(self._poll_s)
            if self._busy():
                free = time.monotonic()
                continue
            if (
                self._catalog.snapshot()["status"] == "unavailable"
                and time.monotonic() - free < self._deadline_s
            ):
                continue
            async with self._lock:
                if not self._queue:
                    return
                if self._busy():
                    continue
                # Off the queue before root sees it: a restart must not run it twice.
                entry = self._queue.pop(0)
                self._save_queue()
                try:
                    request, accepted = await self._prepare(
                        entry["action"], entry["plugin_id"], entry["id"]
                    )
                    await self._start(request, accepted)
                except Refusal as refusal:
                    if refusal.code == "operation_in_progress":
                        self._queue.insert(0, entry)
                        self._save_queue()
                        continue
                    self._remember(self._refused(entry, refusal))
                except Exception:  # noqa: BLE001 — the rest of the queue still runs
                    logger.exception("Could not start the queued plugin operation")
                    self._remember(
                        _ended(
                            entry,
                            "failed",
                            "The server could not start it.",
                            self._clock().timestamp(),
                        )
                    )

    def _refused(self, entry: dict, refusal: Refusal) -> dict:
        """How a queued operation ends that its turn found no longer applied."""
        now = self._clock().timestamp()
        # Its goal came about meanwhile.
        if (entry["action"], refusal.code) in {
            ("install", "already_installed"),
            ("update", "up_to_date"),
            ("uninstall", "not_installed"),
        }:
            return _ended(entry, "ok", None, now)
        return _ended(entry, "failed", refusal.message, now)

    def _busy(self) -> bool:
        """Whether a request now has to wait its turn: one is under way, or
        waits for the helper or a restart, or the server is restarting."""
        if self._in_flight() or self._restarting():
            return True
        if self._pending(Path(self._state_dir()) / REQUEST_FILE) is not None:
            return True
        # A helper that restarted Core may still be finishing, its trigger gone with Core.
        helper = self._helper_record()
        updated = helper.get("updated_at") if helper else None
        return (
            helper is not None
            and helper.get("status") in ("running", "restarting")
            and isinstance(updated, (int, float))
            and 0 <= self._clock().timestamp() - updated < self._deadline_s
        )

    def _remember(self, record: Optional[dict]) -> None:
        if not _finished(record) or any(r.get("id") == record["id"] for r in self._results):
            return
        self._results = [*self._results, dict(record)][-RESULTS_KEPT:]
        self._save_queue()

    def _save_queue(self) -> None:
        data = {
            "schema_version": 1,
            "updated_at": self._clock().timestamp(),
            "operations": self._queue,
            "results": self._results,
        }
        try:
            _write_json(Path(self._state_dir()) / QUEUE_FILE, data, 0o644)
        except OSError as exc:
            logger.warning("Could not save the plugin operation queue: %s", exc)

    def _load_queue(self) -> None:
        """The queue as Core left it, unless it was left too long ago for
        anyone to be waiting for it still."""
        try:
            data = json.loads((Path(self._state_dir()) / QUEUE_FILE).read_text())
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        queue = [e for e in data.get("operations") or () if _queued_entry(e)]
        results = [r for r in data.get("results") or () if isinstance(r, dict)]
        self._results = results[-RESULTS_KEPT:]
        now = self._clock().timestamp()
        updated = data.get("updated_at")
        if not queue or (
            isinstance(updated, (int, float)) and 0 <= now - updated < STALE_REQUEST_SECONDS
        ):
            self._queue = queue
            return
        logger.warning(
            "Not carrying out %d plugin operations queued before the server "
            "stopped: the queue expired",
            len(queue),
        )
        for entry in queue:
            self._remember(_ended(entry, "failed", EXPIRED, now))

    def _submit(self, request: OperationRequest, *, live: bool) -> None:
        path = Path(self._state_dir()) / REQUEST_FILE
        # Two requests from the thread pool must not both pass the pending check.
        with self._submitting:
            pending = self._pending(path)
            if pending is not None:
                raise Refusal(
                    409,
                    "operation_in_progress",
                    f"The server is already working to {pending.action} "
                    f"{pending.plugin_id}.",
                )
            # A restart under way may be past its helper; a request now would never run.
            if self._restarting():
                raise Refusal(
                    409,
                    "operation_in_progress",
                    "The server is already restarting. Try again once it is back.",
                )
            if self._in_flight():
                raise _still_applying()
            _write_json(path, request.model_dump(), 0o640)
            try:
                if live:
                    self._live_trigger()
                else:
                    self._restart()
            except OSError as exc:
                path.unlink(missing_ok=True)
                raise Refusal(
                    500,
                    "restart_failed",
                    "The server could not start the plugin operation.",
                ) from exc

    def _in_flight(self) -> bool:
        following = self._following
        return (following is not None and not following.done()) or self._live_pending()

    def _pending(self, path: Path) -> OperationRequest | None:
        # A request the helper never consumed must not refuse every later one.
        try:
            pending = OperationRequest.model_validate_json(path.read_bytes())
        except (OSError, ValueError):
            return None
        return pending if pending.fresh(self._clock().timestamp()) else None

    async def _follow(
        self, request: OperationRequest, lifecycle: "PluginLifecycle", core: dict
    ) -> None:
        try:
            await self._follow_helper(request, lifecycle, core)
        finally:
            self._remember(self.operation())
            # Fresh for the restart that may have ended it.
            if self._queue:
                self._save_queue()

    async def _follow_helper(
        self, request: OperationRequest, lifecycle: "PluginLifecycle", core: dict
    ) -> None:
        """Keep up with the helper's record until the operation ends.

        An update's plugin is taken down when the helper says it is about to
        replace its files, and the helper is told; what it installed is loaded
        once it reports success. A helper that falls back to a restart ends
        this too: Core is about to go down with it. One whose record has not
        moved for the deadline is given up on — a step may take long, a
        download over a slow link, but not stand still — and a plugin taken
        down for it is listed in error, since its files may be half replaced.
        """
        moved = time.monotonic()
        seen = None
        unloaded = request.action == "uninstall"
        name = request.plugin_id
        while True:
            await asyncio.sleep(self._poll_s)
            record = self._helper_record()
            if record is None or record.get("id") != request.record_id:
                if time.monotonic() - moved > self._deadline_s:
                    self._core_finish(core, "failed", "The installer did not answer.")
                    # Left, the trigger refuses later requests and a restart would run this one.
                    self._live_forget()
                    (Path(self._state_dir()) / REQUEST_FILE).unlink(missing_ok=True)
                    return
                continue
            if record.get("updated_at") != seen:
                seen = record.get("updated_at")
                moved = time.monotonic()
            status = record.get("status")
            if status == "running":
                if record.get("step") == "preparing" and not unloaded:
                    await lifecycle.suspend(name)
                    unloaded = True
                    self._acknowledge(request.requested_at)
                if time.monotonic() - moved > self._deadline_s:
                    core.update(step=record.get("step"), step_index=record.get("step_index", 0))
                    self._core_finish(core, "failed", "The installer did not finish.")
                    if unloaded and request.action != "uninstall":
                        await lifecycle.abandon(name, ABANDONED)
                    return
                continue
            if status == "ok":
                if request.action != "uninstall":
                    steps = STEPS[request.action]
                    core.update(step="loading", step_index=len(steps))
                    try:
                        await lifecycle.load(name, purge=True)
                    except Exception as exc:  # noqa: BLE001 — the type only, for the record
                        self._core_finish(
                            core, "failed", f"{name} did not set up ({type(exc).__name__})."
                        )
                        return
                self._core_finish(core, "ok")
                return
            if status == "failed" and unloaded:
                # The files it was running on are still there.
                await self._reload(lifecycle, name, purge=False)
            # Failed, or restarting: the helper's record is the truth now.
            if self._core is core:
                self._core = None
            return

    def _acknowledge(self, operation_id: str) -> None:
        _write_json(Path(self._state_dir()) / ACK_FILE, {"id": operation_id}, 0o644)

    def _core_finish(
        self, core: dict, status: str, error: Optional[str] = None
    ) -> None:
        core.update(status=status, error=error, finished_at=self._clock().timestamp())

    @staticmethod
    async def _reload(lifecycle: "PluginLifecycle", name: str, *, purge: bool) -> None:
        try:
            await lifecycle.load(name, purge=purge)
        except Exception as exc:  # noqa: BLE001 — the type only: it is logged, not raised
            logger.warning("%s could not be loaded back (%s)", name, type(exc).__name__)

    def _evaluate(self, snapshot: dict, plugin_id: str) -> dict:
        return _plugin(
            self._compatibility.annotate(snapshot, self._renderers()), plugin_id
        )


def _finished(record: Optional[dict]) -> bool:
    return (
        isinstance(record, dict)
        and record.get("status") in ("ok", "failed")
        and bool(record.get("id"))
    )


def _plugin(snapshot: dict, plugin_id: str) -> dict | None:
    return next((p for p in snapshot["plugins"] if p["id"] == plugin_id), None)


def _still_applying() -> Refusal:
    return Refusal(
        409,
        "operation_in_progress",
        "The server is still applying the last plugin operation.",
    )


def _candidate(plugin: dict) -> Candidate | None:
    """What the preflight annotated as installable on this host, if anything."""
    compatibility = plugin["compatibility"]
    version = compatibility["latest_compatible_version"]
    if version is None:
        return None
    release = next(r for r in compatibility["releases"] if r["version"] == version)
    sha256 = next(
        a["sha256"]
        for a in release["artifacts"]
        if a["status"] == "metadata_compatible"
    )
    package = next(
        a["package"]
        for r in plugin["releases"]
        if r["version"] == version
        for a in r["artifacts"]
        if a["sha256"] == sha256
    )
    return Candidate(version, sha256, package["version"])


def _incompatible(plugin: dict) -> str:
    newest = plugin["compatibility"]["releases"][:1]
    reasons = "; ".join(
        _reason_text(reason) for release in newest for reason in release["reasons"]
    )
    return f"No release of {plugin['name']} meets this server's requirements" + (
        f": {reasons}." if reasons else "."
    )


@dataclass(frozen=True)
class LiveTools:
    """What the helper needs of the box to apply an operation beside a
    running Core, each replaceable for tests."""

    extract_wheel: Callable[[Path, Path], Path]
    pip_report: Callable[[Path], dict]
    installed_distributions: Callable[[], dict[str, str]]
    installed_requirements: Callable[[str], dict[str, SpecifierSet]]
    has_extension_modules: Callable[[Path], bool]
    installed_has_extension_modules: Callable[[str], bool]
    pip_install: Callable[[Path], None]
    wait_for_unload: Callable[[Path, str], bool]
    marker: Callable[[], Iterator[None]]
    before_stop: Callable[[], None]

    @classmethod
    def real(cls) -> "LiveTools":
        return cls(
            extract_wheel=_extract_wheel,
            pip_report=_pip_report,
            installed_distributions=_installed_distributions,
            installed_requirements=_installed_requirements,
            has_extension_modules=_wheel_has_extension_modules,
            installed_has_extension_modules=_installed_has_extension_modules,
            pip_install=_pip_install,
            wait_for_unload=_wait_for_unload,
            marker=_live_marker,
            # The record says "restarting" a moment before Core is stopped,
            # so a client polling it learns why its connection goes.
            before_stop=lambda: time.sleep(2),
        )


def apply(
    state_dir: Path,
    *,
    fetch_catalog: Callable[[], dict],
    download: Callable[[str, str, int, Path], None],
    run: Callable[[list[str]], str],
    package_version: Callable[[str], str | None],
    live: bool = False,
    tools: Optional[LiveTools] = None,
    clock: Callable[[], float] = time.time,
) -> int:
    """Carry out the pending request as root, recording the outcome for Core.

    The request is consumed before anything runs, so a crash cannot replay it
    at every restart. One that is not :meth:`~OperationRequest.fresh` is
    recorded as failed instead: nobody is waiting for it any more, and the
    restart that runs the helper may be for something else. With ``live``
    Core keeps running: it is asked to unload the plugin before its files
    change and loads the result itself — unless the release cannot be taken
    into a running process, when the helper stops Core, installs, and starts
    it again, as without ``live``.
    """
    request_path = state_dir / REQUEST_FILE
    if not request_path.is_file():
        return 0
    result_path = state_dir / RESULT_FILE
    try:
        request = OperationRequest.model_validate_json(request_path.read_bytes())
    except ValueError:
        _Record(result_path, _record_of(None, clock()), clock).finish(
            "failed", "The request could not be read."
        )
        return 1
    finally:
        request_path.unlink(missing_ok=True)
    record = _Record(result_path, _record_of(request, clock()), clock)
    if not request.fresh(clock()):
        logger.warning(
            "Not carrying out %s %s requested at %s: the request expired",
            request.action,
            request.distribution,
            request.requested_at,
        )
        record.finish("failed", EXPIRED)
        return 0
    logger.info("%s %s", request.action, request.distribution)
    try:
        if request.action == "uninstall":
            _uninstall(request, record, run, package_version, live=live, tools=tools)
        else:
            _install(
                request,
                record,
                fetch_catalog,
                download,
                run,
                package_version,
                live=live,
                tools=tools or LiveTools.real(),
            )
        record.finish("ok")
    except Failure as exc:
        record.finish("failed", str(exc))
    except subprocess.CalledProcessError as exc:
        record.finish(
            "failed", f"{Path(exc.cmd[0]).name} did not complete; see the helper's log."
        )
    except httpx.HTTPError as exc:
        # The message may quote a signed download URL; the type says enough.
        record.finish(
            "failed", f"The package could not be downloaded ({type(exc).__name__})."
        )
    except OSError as exc:
        record.finish("failed", f"{exc.strerror or exc}.")
    except Exception:
        # Anything else would leave the record at "running" for good.
        logger.exception("Plugin operation crashed")
        record.finish("failed", "The installer failed unexpectedly.")
    if record.data["status"] == "failed":
        logger.error("Plugin operation failed: %s", record.data["error"])
    return 0 if record.data["status"] == "ok" else 1


def _install(
    request, record, fetch_catalog, download, run, package_version, *, live, tools
) -> None:
    record.step("downloading")
    catalog = fetch_catalog()
    plugin = _plugin(catalog, request.plugin_id)
    gone = Failure("The catalog no longer lists this plugin release. Try again.")
    if (
        plugin is None
        or plugin["distribution"] != request.distribution
        or plugin["delivery"] != "independent"
    ):
        raise gone
    release = next(
        (
            r
            for r in plugin["releases"]
            if r["version"] == request.version and not r["withdrawn"]
        ),
        None,
    )
    artifacts = [
        a
        for a in (release["artifacts"] if release else [])
        if a["format"] == "deb"
        and a["sha256"] == request.artifact_sha256
        and a["package"]["name"] == request.distribution
    ]
    if len(artifacts) != 1:
        raise gone
    artifact = artifacts[0]
    # Disk, not the Pi's tmpfs /tmp; apt fetches local files as _apt, which must read them.
    with tempfile.TemporaryDirectory(
        prefix="kalinka-plugin.", dir=SCRATCH_DIR
    ) as scratch:
        os.chmod(scratch, 0o755)
        package = Path(scratch) / artifact["filename"]
        download(
            artifact["url"],
            artifact["sha256"],
            artifact["size_bytes"],
            package,
            keepalive=record.touch,
        )
        os.chmod(package, 0o644)
        record.step("checking")
        with record.kept_alive():
            plan = _plan_install(run, request.distribution, package)
        wheel = tools.extract_wheel(package, Path(scratch))
        replaced = _check_python_dependencies(request, wheel, tools)
        in_place = live
        if live:
            blocker = _live_blocker(request, plan, wheel, replaced, tools)
            if blocker is not None:
                logger.info("Restarting to %s %s: %s", request.action, request.distribution, blocker)
                in_place = False
            elif request.action == "update":
                record.step("preparing")
                if not tools.wait_for_unload(record.directory, request.requested_at):
                    logger.info("Core did not unload %s; restarting instead", request.distribution)
                    in_place = False
        install = APT + ["install", "-y", "--no-install-recommends", str(package)]
        if in_place:
            record.step("installing_package")
            with tools.marker():
                run(install)
            record.step("installing_environment")
            tools.pip_install(wheel)
        elif live:
            record.restarting()
            tools.before_stop()
            run(["systemctl", "stop", CORE_UNIT])
            try:
                record.step("installing_package")
                run(install)
            finally:
                # Started here, not by a restart service: bootstrap installs the wheel.
                run(["systemctl", "start", CORE_UNIT])
        else:
            run(["systemctl", "stop", CORE_UNIT])
            record.step("installing_package")
            run(install)
    if package_version(request.distribution) != artifact["package"]["version"]:
        raise Failure("The package did not end up installed.")


def _check_python_dependencies(request, wheel: Path, tools: LiveTools) -> list[str]:
    """Check before stopping Core or applying the deb, even on a restart.

    Returns the installed libraries the plugin would replace. One that another
    installed package needs at its present version is refused: a restart would
    still leave that package broken.
    """
    own = canonicalize_name(request.distribution)
    report = tools.pip_report(wheel)
    if not isinstance(report, dict) or not isinstance(report.get("install"), list):
        raise Failure("pip returned an invalid installation plan.")
    planned = {}
    for item in report["install"]:
        info = item.get("metadata") if isinstance(item, dict) else None
        if not isinstance(info, dict) or not info.get("name") or not info.get("version"):
            raise Failure("pip returned incomplete package metadata.")
        planned[canonicalize_name(info["name"])] = info["version"]
    installed = tools.installed_distributions()
    replaced = [
        name
        for name, version in planned.items()
        if name != own and name in installed and installed[name] != version
    ]
    for name in replaced:
        for dependent, wanted in tools.installed_requirements(name).items():
            # pip has already checked the requirements of what it installs.
            if dependent == own or dependent in planned:
                continue
            if not wanted.contains(planned[name], prereleases=True):
                raise Failure(
                    f"The plugin would replace {name} {installed[name]} with "
                    f"{planned[name]}, which {dependent} does not work with. "
                    "Install a compatible plugin version."
                )
    return replaced


def _live_blocker(
    request, plan: str, wheel: Path, replaced: list[str], tools: LiveTools
) -> Optional[str]:
    """Why the running server cannot take the release in, or None. System
    packages, replaced libraries and native modules require a restart."""
    own = canonicalize_name(request.distribution)
    for line in plan.splitlines():
        step, _, rest = line.partition(" ")
        name = rest.split(" ", 1)[0]
        if step in {"Inst", "Conf"} and canonicalize_name(name) != own:
            return f"it brings {name}"
    if replaced:
        return f"it replaces {', '.join(replaced)}"
    if request.action == "update" and (
        tools.has_extension_modules(wheel) or tools.installed_has_extension_modules(own)
    ):
        return "it carries compiled modules"
    return None


def _plan_install(run, distribution: str, package: Path) -> str:
    """apt's plan for installing ``package``, checked, with the system packages
    it brings already downloaded while Core still runs.

    An image ships without apt's package lists and nothing on it fetches them;
    old ones name packages the mirrors have since replaced. Either way they are
    refreshed and the plan made again, once.
    """
    try:
        return _fetch_plan(run, distribution, package)
    except subprocess.CalledProcessError as exc:
        if not _lists_may_be_behind(exc):
            raise
    logger.info("Refreshing the system's package lists for %s", distribution)
    try:
        run(APT + ["update", "--error-on=any"])
        complete = True
    except subprocess.CalledProcessError:
        # One unreachable source leaves the others' lists usable.
        complete = False
    try:
        return _fetch_plan(run, distribution, package)
    except subprocess.CalledProcessError as exc:
        if not _lists_may_be_behind(exc):
            raise
        raise _refusal(run, distribution, exc, complete) from exc


def _fetch_plan(run, distribution: str, package: Path) -> str:
    install = ["install", "-y", "--no-install-recommends"]
    plan = run(APT + ["-s", *install, str(package)])
    _check_install_plan(plan)
    brought = _system_packages(plan, distribution)
    if brought:
        logger.info("%s brings system packages: %s", distribution, ", ".join(brought))
        run(APT + [*install, DOWNLOAD_ONLY, str(package)])
    return plan


def _system_packages(plan: str, distribution: str) -> list[str]:
    steps = [line.split() for line in plan.splitlines() if line.startswith("Inst ")]
    return [step[1] for step in steps if step[1] != distribution]


def _not_fetched(exc: subprocess.CalledProcessError) -> bool:
    output = exc.output or ""
    return "Failed to fetch" in output or "Unable to fetch" in output


def _lists_may_be_behind(exc: subprocess.CalledProcessError) -> bool:
    return _not_fetched(exc) or "unmet dependencies" in (exc.output or "")


def _refusal(
    run, distribution: str, exc: subprocess.CalledProcessError, complete: bool
) -> Exception:
    """What to tell the listener once refreshed lists did not help either;
    ``complete`` is whether every source's list was downloaded."""
    if _not_fetched(exc):
        return Failure(f"The system packages it needs could not be downloaded. {CHECK_CONNECTION}")
    unmet = unmet_dependencies(exc.output or "", distribution)
    if not unmet and complete:
        return exc
    reason = (
        needs(unmet, lambda name: _offered_version(run, name))
        if unmet
        else "apt could not find the system packages it needs."
    )
    if not complete:
        reason += (
            " Some package lists could not be downloaded, which may be why. "
            + CHECK_CONNECTION
        )
    return Failure(reason)


def _offered_version(run, name: str) -> Optional[str]:
    try:
        return candidate(run(["apt-cache", "policy", name]))
    except (subprocess.CalledProcessError, OSError):
        return None


def _check_install_plan(plan: str) -> None:
    for line in plan.splitlines():
        step, _, rest = line.partition(" ")
        name = rest.split(" ", 1)[0]
        if step == "Remv":
            raise Failure(f"Installing it would remove {name}.")
        if step in {"Inst", "Conf"} and name in PROTECTED_PACKAGES:
            raise Failure(f"Installing it would replace {name}.")


def _uninstall(request, record, run, package_version, *, live, tools) -> None:
    record.step("checking")
    plan = run(APT + ["-s", "remove", "-y", request.distribution])
    removed = [
        line.split()[1] for line in plan.splitlines() if line.startswith("Remv ")
    ]
    others = [name for name in removed if name != request.distribution]
    if others:
        raise Failure(f"Removing it would also remove {', '.join(others)}.")
    record.step("removing_package")
    remove = APT + ["remove", "-y", request.distribution]
    if live:
        with tools.marker():
            run(remove)
    else:
        run(["systemctl", "stop", CORE_UNIT])
        run(remove)
    if package_version(request.distribution) is not None:
        raise Failure("The package is still installed.")


def _fetch_catalog() -> dict:
    catalog = PublicCatalog.from_environment()
    asyncio.run(catalog.refresh())
    snapshot = catalog.snapshot()
    if snapshot["status"] != "available":
        detail = f" ({snapshot['error']})" if snapshot["error"] else ""
        raise Failure(f"The plugin catalog could not be fetched{detail}.")
    return snapshot


def _download_url(value: str) -> None:
    """A redirect may add a signed query, but never leave HTTPS on port 443."""
    parts = urlsplit(value)
    if (
        len(value) > 2048
        or parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise Failure("The package download left HTTPS.")


def _download(
    url: str,
    sha256: str,
    size_bytes: int,
    dest: Path,
    *,
    transport: httpx.BaseTransport | None = None,
    keepalive: Callable[[], None] = lambda: None,
) -> None:
    if not 0 < size_bytes <= MAX_ARTIFACT_BYTES:
        raise Failure("The package is larger than this installer accepts.")
    digest = hashlib.sha256()
    received = 0
    with httpx.Client(
        follow_redirects=False,
        trust_env=False,
        timeout=30,
        headers={"User-Agent": "Kalinka-Plugin-Installer/1"},
        transport=transport,
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            _download_url(url)
            with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                if response.status_code != 200:
                    raise Failure(
                        f"The package download answered HTTP {response.status_code}."
                    )
                with open(dest, "wb") as out:
                    for chunk in response.iter_bytes():
                        received += len(chunk)
                        if received > size_bytes:
                            break
                        digest.update(chunk)
                        out.write(chunk)
                        keepalive()
                break
        else:
            raise Failure("The package download redirected too many times.")
    if received != size_bytes or digest.hexdigest() != sha256:
        raise Failure("The package is not the one the catalog describes.")


def _run(command: list[str]) -> str:
    logger.info("Running: %s", " ".join(command))
    # check=True would raise past the print below, dropping apt's stdout detail.
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "LC_ALL": "C",
            "DEBIAN_FRONTEND": "noninteractive",
        },
    )
    if completed.stdout:
        print(completed.stdout, end="", flush=True)
    completed.check_returncode()
    return completed.stdout


def _pip_env() -> dict[str, str]:
    """pip as bootstrap.sh runs it: piwheels beside PyPI, wheels only, the
    service's cache rather than root's home."""
    cache = "/var/cache/kalinka"
    return {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "LC_ALL": "C",
        "XDG_CACHE_HOME": cache,
        "PIP_CACHE_DIR": f"{cache}/pip",
        "PIP_INDEX_URL": os.environ.get("PIP_INDEX_URL", "https://www.piwheels.org/simple"),
        "PIP_EXTRA_INDEX_URL": os.environ.get("PIP_EXTRA_INDEX_URL", "https://pypi.org/simple"),
    }


def _pip_install_wheel(wheel: Path, *options: str) -> None:
    command = [
        sys.executable, "-m", "pip", "install", "--upgrade", "--no-input",
        "--only-binary=:all:", "--constraint", constraints_path(),
        *options, str(wheel),
    ]
    logger.info("Running: %s", " ".join(command))
    subprocess.run(command, check=True, env=_pip_env())


def _extract_wheel(package: Path, scratch: Path) -> Path:
    payload = scratch / "payload"
    subprocess.run(["dpkg-deb", "-x", str(package), str(payload)], check=True)
    wheels = sorted((payload / "opt/kalinka/wheels").glob("*.whl"))
    if len(wheels) != 1:
        raise Failure("The package does not carry one plugin wheel.")
    return wheels[0]


def _pip_report(wheel: Path) -> dict:
    report = wheel.parent / "pip-report.json"
    try:
        _pip_install_wheel(wheel, "--dry-run", "--report", str(report), "--quiet")
        return json.loads(report.read_text())
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        raise Failure(
            "The plugin's requirements could not be resolved with this Kalinka "
            "release. Check the installer log for details."
        ) from exc


def _installed_distributions() -> dict[str, str]:
    found: dict[str, str] = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if name:
            found[canonicalize_name(name)] = dist.version or ""
    return found


def _installed_requirements(name: str) -> dict[str, SpecifierSet]:
    """The versions of ``name`` each installed distribution accepts."""
    found: dict[str, SpecifierSet] = {}
    for dist in metadata.distributions():
        for line in dist.requires or ():
            try:
                requirement = Requirement(line)
            except InvalidRequirement:
                continue
            if canonicalize_name(requirement.name) != name:
                continue
            if requirement.marker and not requirement.marker.evaluate({"extra": ""}):
                continue
            dependent = canonicalize_name(dist.metadata["Name"])
            found[dependent] = found.get(dependent, SpecifierSet()) & requirement.specifier
    return found


def _wheel_has_extension_modules(wheel: Path) -> bool:
    with zipfile.ZipFile(wheel) as archive:
        return any(name.endswith(EXTENSION_SUFFIXES) for name in archive.namelist())


def _installed_has_extension_modules(distribution: str) -> bool:
    try:
        files = metadata.distribution(distribution).files or ()
    except metadata.PackageNotFoundError:
        return False
    return any(str(path).endswith(EXTENSION_SUFFIXES) for path in files)


def _pip_install(wheel: Path) -> None:
    try:
        _pip_install_wheel(wheel)
    except subprocess.CalledProcessError as exc:
        raise Failure(
            "The plugin could not be installed into the server's environment."
        ) from exc


def _wait_for_unload(state_dir: Path, operation_id: str) -> bool:
    """Whether Core unloaded the plugin for this operation within the time
    allowed; its acknowledgement is consumed either way."""
    ack = state_dir / ACK_FILE
    deadline = time.monotonic() + ACK_TIMEOUT_S
    while True:
        try:
            if json.loads(ack.read_text()).get("id") == operation_id:
                ack.unlink(missing_ok=True)
                return True
        except (OSError, ValueError, AttributeError):
            pass
        if time.monotonic() >= deadline:
            ack.unlink(missing_ok=True)
            return False
        time.sleep(0.5)


@contextmanager
def _live_marker() -> Iterator[None]:
    marker = Path(LIVE_MARKER)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch(mode=0o644)
    try:
        yield
    finally:
        marker.unlink(missing_ok=True)


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, handlers=[make_handler()])
    live = "--live" in (sys.argv[1:] if argv is None else argv)
    return apply(
        Path(paths.state_dir()),
        fetch_catalog=_fetch_catalog,
        download=_download,
        run=_run,
        package_version=installed_package_version,
        live=live,
        tools=LiveTools.real(),
    )


if __name__ == "__main__":
    raise SystemExit(main())
