"""AcoustID device approval on the server's event loop."""

import asyncio
import socket
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

import requests
from kalinka_plugin_sdk import ConfigOption
from pydantic import AwareDatetime, BaseModel, Field

from .config_model import AcoustIDAction, AcoustIDConfig
from .enricher.acoustid_keys import clean_key, key_headers

_SECTION = "enricher.plugins.acoustid."
ACCOUNT = _SECTION + "account"
APP_KEY = _SECTION + "api_key"
PENDING = _SECTION + "pending_link"
USER_KEY = _SECTION + "user_key"
_POLL_SECONDS = 5
_FAILURES = {
    "declined": "The connection was declined.",
    "expired": "The code expired.",
    "revoked": "The connection was revoked.",
    "unknown": "AcoustID no longer recognises this connection.",
}


class _Link(BaseModel):
    """Only the approval code may leave the encrypted pending record."""

    application: str = Field(repr=False)
    key: str = Field(repr=False, pattern=r"^[A-Za-z0-9_-]+$", max_length=128)
    code: str = Field(repr=False, pattern=r"^[A-Za-z0-9]{4}-[A-Za-z0-9]{4}$")
    expires: AwareDatetime

    def remaining(self) -> float:
        return (self.expires - datetime.now(timezone.utc)).total_seconds()

    def instructions(self, *, retrying: bool = False) -> str:
        notice = "Retrying the approval check. " if retrying else ""
        return (
            f"{notice}[Approve Kalinka on AcoustID](https://acoustid.org/link?code={self.code}) "
            "or enter this code at [acoustid.org/link](https://acoustid.org/link) "
            f"on another device.\n`{self.code}`"
        )


class _LinkError(Exception):
    """A safe explanation of a failure, independent of the response text."""


def _post(method: str, application: str, user: str = "") -> dict:
    try:
        response = requests.post(
            f"https://api.acoustid.org/v2/user/{method}",
            headers=key_headers(application, user),
            data={} if user else {"device": socket.gethostname()[:100]},
            timeout=(3, 5),
            allow_redirects=False,
        )
        if response.status_code == 429:
            raise _LinkError("Too many AcoustID requests. Try again later.")
        body = response.json()
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict) and error.get("code") == 4:
                raise _LinkError("AcoustID rejected the application key.")
            if response.status_code == 200 and body.get("status") == "ok":
                return body
    except (requests.RequestException, ValueError, OSError):
        pass
    raise _LinkError("Could not reach AcoustID. Try again later.")


def _request_link(application: str) -> _Link:
    try:
        user = _post("request_link", application)["user"]
        link = _Link(application=application, key=user["apikey"], **user["link"])
        if len({application, link.key, link.code}) == 3:
            return link
    except (TypeError, KeyError, ValueError):
        pass
    raise _LinkError("AcoustID returned an invalid link. Try again later.")


def _status(link: _Link) -> str:
    key = _post("link_status", link.application, link.key).get("key")
    state = key.get("state") if isinstance(key, dict) else None
    if isinstance(state, str) and state in ("pending", "approved", *_FAILURES):
        return state
    raise _LinkError("Could not check the AcoustID connection.")


class AcoustIDAccount:
    """One pending request per library. Only approval replaces the active key."""

    def __init__(
        self,
        config: AcoustIDConfig,
        save: Callable[[Mapping[str, str]], None] | None,
        changed: Callable[[], None],
    ):
        self._config = config
        self._save = save
        self._changed = changed
        self._task: asyncio.Task | None = None
        self.message = ""

    def actions(self) -> list[ConfigOption]:
        """Offer only actions that can be taken in the current account state."""
        if self._config.pending_link:
            return [
                ConfigOption(
                    value=AcoustIDAction.CANCEL, label="Cancel", action="cancel"
                )
            ]
        if clean_key(self._config.user_key):
            return [
                ConfigOption(
                    value=AcoustIDAction.CONNECT,
                    label="Switch account",
                    action="secondary",
                ),
                ConfigOption(
                    value=AcoustIDAction.DISCONNECT,
                    label="Disconnect",
                    description="This removes the AcoustID account from this player.",
                    action="destructive",
                ),
            ]
        return [
            ConfigOption(
                value=AcoustIDAction.CONNECT,
                label=AcoustIDAction.CONNECT,
                action="primary",
            )
        ]

    def _store(self, changes: dict[str, str]) -> None:
        assert self._save is not None
        try:
            self._save(changes)
        except (OSError, ValueError):
            raise _LinkError("Could not save the AcoustID connection.") from None

    async def close(self) -> None:
        """Stop polling without discarding a request that can resume on startup."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def _stopping(self) -> bool:
        """A mixed save can leave a cancellation waiting for a server restart."""
        return self._config.account in (
            AcoustIDAction.CANCEL,
            AcoustIDAction.DISCONNECT,
        )

    async def apply(self, action: AcoustIDAction) -> None:
        """Handle a saved action or resume a pending link after a restart."""
        await self.close()
        self.message = ""
        if self._save is None:
            if action != AcoustIDAction.NONE or self._config.pending_link:
                self.message = "Update Kalinka Server to connect an AcoustID account."
            return
        try:
            if action == AcoustIDAction.DISCONNECT:
                self._store({PENDING: "", USER_KEY: ""})
                self._changed()
                self.message = "AcoustID account removed from this player."
                return
            if action == AcoustIDAction.CANCEL:
                if self._config.pending_link:
                    self._store({PENDING: ""})
                    if not clean_key(self._config.user_key):
                        self.message = "Connection cancelled."
                return
            application = self._config.application_key
            pending = self._config.pending_link
            if pending:
                try:
                    link = _Link.model_validate_json(pending)
                except ValueError:
                    link = None
                if link and link.application == application and link.remaining() > 0:
                    self._watch(link)
                    return
                self._store({PENDING: ""})
                self.message = "The previous link is no longer valid. Connect again."
            if action != AcoustIDAction.CONNECT:
                return
            if not application:
                raise _LinkError("An AcoustID application key is required to connect.")
            self.message = "Requesting a link from AcoustID…"
            # The server gives live settings changes three seconds.
            link = await asyncio.wait_for(
                asyncio.to_thread(_request_link, application), 2.5
            )
            if self._stopping() or self._config.application_key != application:
                return
            if link.remaining() <= 0:
                raise _LinkError("The code expired. Connect again.")
            self._store({PENDING: link.model_dump_json()})
            self._watch(link)
        except TimeoutError:
            self.message = "AcoustID took too long to answer. Try again."
        except _LinkError as exc:
            self.message = str(exc)

    def _watch(self, link: _Link) -> None:
        self.message = link.instructions()
        self._task = asyncio.create_task(self._poll(link))

    async def _poll(self, link: _Link) -> None:
        original = self._config.user_key
        delay = _POLL_SECONDS
        try:
            while (remaining := link.remaining()) > 0:
                await asyncio.sleep(min(delay, remaining))
                if link.remaining() <= 0:
                    break
                try:
                    state = await asyncio.wait_for(
                        asyncio.to_thread(_status, link), link.remaining()
                    )
                except TimeoutError:
                    break
                except _LinkError:
                    delay = min(60, delay * 2)
                    self.message = link.instructions(retrying=True)
                    continue
                if (
                    self._stopping()
                    or self._config.application_key != link.application
                    or self._config.user_key != original
                ):
                    return
                if state == "approved":
                    self._store({USER_KEY: link.key, PENDING: ""})
                    self._changed()
                    self.message = ""
                    return
                if state != "pending":
                    self._discard(state)
                    return
                delay = _POLL_SECONDS
                self.message = link.instructions()
            self._discard("expired")
        except _LinkError as exc:
            self.message = str(exc)

    def _discard(self, state: str) -> None:
        self._store({PENDING: ""})
        action = (
            "Switch account"
            if clean_key(self._config.user_key)
            else AcoustIDAction.CONNECT.value
        )
        self.message = f"{_FAILURES[state]} Choose {action} to try again."
