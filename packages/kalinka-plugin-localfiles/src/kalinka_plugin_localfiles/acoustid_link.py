"""AcoustID device approval on the server's event loop."""

import asyncio
import logging
import socket
from asyncio import CancelledError
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from time import monotonic

import requests
from kalinka_plugin_sdk import ConfigOption
from pydantic import AwareDatetime, BaseModel, Field

from .config_model import AcoustIDAction, AcoustIDConfig
from .enricher.acoustid_keys import clean_key, key_headers

logger = logging.getLogger(__name__.split(".")[-1])

_SECTION = "enricher.plugins.acoustid."
ACCOUNT = _SECTION + "account"
APP_KEY = _SECTION + "api_key"
PENDING = _SECTION + "pending_link"
USER_KEY = _SECTION + "user_key"
_POLL_SECONDS = 5
# Leave room for persistence within the server's three-second plugin deadline.
_REQUEST_TIMEOUT = 2.5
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

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _elapsed_ms(start: float) -> float:
    return (monotonic() - start) * 1000


def _post(method: str, application: str, user: str = "") -> dict:
    unavailable = "Could not reach AcoustID. Try again later."
    try:
        response = requests.post(
            f"https://api.acoustid.org/v2/user/{method}",
            headers=key_headers(application, user),
            data={} if user else {"device": socket.gethostname()[:100]},
            timeout=(3, 5),
            allow_redirects=False,
        )
    except requests.Timeout:
        raise _LinkError(f"{method} network timeout", unavailable) from None
    except requests.exceptions.SSLError:
        raise _LinkError(f"{method} TLS failure", unavailable) from None
    except requests.ConnectionError:
        raise _LinkError(f"{method} connection failure", unavailable) from None
    except (requests.RequestException, ValueError, OSError):
        raise _LinkError(f"{method} transport failure", unavailable) from None
    status = response.status_code
    if type(status) is not int or not 100 <= status <= 599:
        raise _LinkError(f"{method} invalid HTTP status", unavailable)
    result = f"{method} HTTP {status}"
    if status == 429:
        raise _LinkError(
            f"{result} rate limited", "Too many AcoustID requests. Try again later."
        )
    try:
        body = response.json()
    except (requests.RequestException, ValueError, OSError):
        raise _LinkError(f"{result} invalid JSON", unavailable) from None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("code") == 4:
            raise _LinkError(
                f"{result} application rejected",
                "AcoustID rejected the application key.",
            )
        if status == 200 and body.get("status") == "ok":
            return body
    raise _LinkError(f"{result} invalid response", unavailable)


def _request_link(application: str) -> _Link:
    try:
        user = _post("request_link", application)["user"]
        link = _Link(application=application, key=user["apikey"], **user["link"])
        if len({application, link.key, link.code}) == 3:
            return link
    except (TypeError, KeyError, ValueError):
        pass
    raise _LinkError(
        "request_link HTTP 200 invalid link",
        "AcoustID returned an invalid link. Try again later.",
    )


def _status(link: _Link) -> str:
    key = _post("link_status", link.application, link.key).get("key")
    state = key.get("state") if isinstance(key, dict) else None
    if isinstance(state, str) and state in ("pending", "approved", *_FAILURES):
        return state
    raise _LinkError(
        "HTTP 200 invalid approval state", "Could not check the AcoustID connection."
    )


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

    def _store(self, step: str, changes: dict[str, str]) -> None:
        assert self._save is not None
        started = monotonic()
        try:
            self._save(changes)
        except (OSError, ValueError):
            logger.warning(
                "AcoustID %s failed after %.1f ms", step, _elapsed_ms(started)
            )
            raise _LinkError(
                "save failed", "Could not save the AcoustID connection."
            ) from None
        logger.info("AcoustID %s took %.1f ms", step, _elapsed_ms(started))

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
        started = monotonic()
        await self.close()
        self.message = ""
        if self._save is None:
            if action != AcoustIDAction.NONE or self._config.pending_link:
                logger.warning(
                    "AcoustID connection requires server support for saving credentials"
                )
                self.message = "Update Kalinka Server to connect an AcoustID account."
            return
        try:
            if action == AcoustIDAction.DISCONNECT:
                self._store("disconnect", {PENDING: "", USER_KEY: ""})
                self._changed()
                self.message = "AcoustID account removed from this player."
                return
            if action == AcoustIDAction.CANCEL:
                if self._config.pending_link:
                    self._store("cancel pending link", {PENDING: ""})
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
                remaining = link.remaining() if link else 0
                if link and link.application == application and remaining > 0:
                    logger.info(
                        "AcoustID resuming pending link (%.1f s remaining)",
                        remaining,
                    )
                    self._watch(link)
                    return
                self._store("clear invalid or expired link", {PENDING: ""})
                self.message = "The previous link is no longer valid. Connect again."
            if action == AcoustIDAction.CONNECT:
                await self._connect(application, started)
        except CancelledError:
            logger.info(
                "AcoustID account action cancelled after %.1f ms", _elapsed_ms(started)
            )
            raise
        except _LinkError as exc:
            logger.warning(
                "AcoustID account action failed after %.1f ms (%s)",
                _elapsed_ms(started),
                exc.reason,
            )
            self.message = str(exc)

    async def _connect(self, application: str, started: float) -> None:
        if not application:
            raise _LinkError(
                "missing application key",
                "An AcoustID application key is required to connect.",
            )
        logger.info("AcoustID requesting a new link")
        self.message = "Requesting a link from AcoustID…"
        requested = monotonic()
        try:
            link = await asyncio.wait_for(
                asyncio.to_thread(_request_link, application), _REQUEST_TIMEOUT
            )
        except TimeoutError:
            logger.warning(
                "AcoustID request_link timed out after %.1f ms", _elapsed_ms(requested)
            )
            self.message = "AcoustID took too long to answer. Try again."
            return
        except _LinkError as exc:
            logger.warning(
                "AcoustID request failed after %.1f ms (%s)",
                _elapsed_ms(requested),
                exc.reason,
            )
            self.message = str(exc)
            return
        logger.info("AcoustID request_link HTTP 200 in %.1f ms", _elapsed_ms(requested))
        if self._stopping() or self._config.application_key != application:
            logger.info("AcoustID discarded link after settings changed")
            return
        if link.remaining() <= 0:
            raise _LinkError("link already expired", "The code expired. Connect again.")
        self._store("save pending link", {PENDING: link.model_dump_json()})
        remaining = link.remaining()
        if remaining <= 0:
            self._store("clear expired link", {PENDING: ""})
            raise _LinkError(
                "link expired during save", "The code expired. Connect again."
            )
        logger.info(
            "AcoustID link ready for display after %.1f ms (%.1f s remaining)",
            _elapsed_ms(started),
            remaining,
        )
        self._watch(link)

    def _watch(self, link: _Link) -> None:
        self.message = link.instructions()
        self._task = asyncio.create_task(self._poll(link))

    async def _poll(self, link: _Link) -> None:
        started = monotonic()
        original = self._config.user_key
        delay = _POLL_SECONDS
        checks = 0
        try:
            while (remaining := link.remaining()) > 0:
                await asyncio.sleep(min(delay, remaining))
                if link.remaining() <= 0:
                    break
                checks += 1
                checking = monotonic()
                try:
                    state = await asyncio.wait_for(
                        asyncio.to_thread(_status, link), link.remaining()
                    )
                except TimeoutError:
                    logger.warning(
                        "AcoustID link_status timed out after %.1f ms",
                        _elapsed_ms(checking),
                    )
                    break
                except _LinkError as exc:
                    delay = min(60, delay * 2)
                    retry = delay < link.remaining()
                    logger.warning(
                        "AcoustID approval check %d failed after %.1f ms (%s), %s",
                        checks,
                        _elapsed_ms(checking),
                        exc.reason,
                        (
                            f"retry in {delay:g} s"
                            if retry
                            else "link expires before the next retry"
                        ),
                    )
                    self.message = link.instructions(retrying=retry)
                    continue
                repeated = state == "pending" and checks > 1 and delay == _POLL_SECONDS
                log = logger.debug if repeated else logger.info
                log(
                    "AcoustID link_status check %d returned %s in %.1f ms (HTTP 200)",
                    checks,
                    state,
                    _elapsed_ms(checking),
                )
                if (
                    self._stopping()
                    or self._config.application_key != link.application
                    or self._config.user_key != original
                ):
                    logger.info(
                        "AcoustID stopped checking approval after settings changed"
                    )
                    return
                if state == "approved":
                    wait_ms = _elapsed_ms(started)
                    self._store(
                        "save approved account", {USER_KEY: link.key, PENDING: ""}
                    )
                    self._changed()
                    self.message = ""
                    logger.info(
                        "AcoustID connected after %.1f ms waiting for approval (checks=%d)",
                        wait_ms,
                        checks,
                    )
                    return
                if state != "pending":
                    self._discard(state, started)
                    return
                delay = _POLL_SECONDS
                self.message = link.instructions()
            self._discard("expired", started)
        except CancelledError:
            logger.info(
                "AcoustID approval polling stopped after %.1f ms", _elapsed_ms(started)
            )
            raise
        except _LinkError as exc:
            logger.warning(
                "AcoustID approval failed after %.1f ms (%s)",
                _elapsed_ms(started),
                exc.reason,
            )
            self.message = str(exc)

    def _discard(self, state: str, started: float) -> None:
        logger.warning(
            "AcoustID approval %s after %.1f ms", state, _elapsed_ms(started)
        )
        self._store("clear pending link", {PENDING: ""})
        action = (
            "Switch account"
            if clean_key(self._config.user_key)
            else AcoustIDAction.CONNECT.value
        )
        self.message = f"{_FAILURES[state]} Choose {action} to try again."
