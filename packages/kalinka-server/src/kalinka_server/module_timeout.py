"""Hard per-call timeout around input-module interfaces.

The SDK's ``InputModule`` latency contract says every call serves a
real-time request and must finish within the server's per-call budget.
This wrapper is the server-side enforcement: it doesn't matter what the
plugin does — a call that overruns is cancelled and surfaces as a
``TimeoutError``, which the call sites already treat like any other
plugin failure (a failed leg, a dropped shelf, a 503 on /browse).

Every ``InputModule`` protocol method is bound concretely in ``__init__``
so that ``isinstance(proxy, InputModule)`` still holds. This is load-bearing:
the server gates every module behind ``isinstance(..., InputModule)`` (browse
root, source resolution), and Python 3.12 changed
``runtime_checkable`` protocol checks to resolve members by *static* lookup,
which does NOT trigger ``__getattr__``. A pure-``__getattr__`` proxy therefore
silently fails the check on 3.12+ (every module skipped, empty catalog), even
though ``hasattr`` still reports every method. Binding real delegates keeps the
proxy indistinguishable from the module on all Python versions.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging

from kalinka_plugin_sdk.inputmodule import InputModule, SourceUnavailableError

logger = logging.getLogger(__name__.split(".")[-1])

# Keep in sync with the latency contract stated on the SDK's InputModule
# docstring — plugins size their backend HTTP timeouts against this.
PLUGIN_CALL_TIMEOUT_S = 3.0
# The same contract's longer budget for get_track_source, which may wait on
# storage or a backend just before the renderer needs the track.
TRACK_SOURCE_TIMEOUT_S = 8.0
# A large local catalogue may be cold, a read of it can wait for others to
# finish, and a Smart Search can queue behind a background suggestion probe.
# Leave room under the app's 10s deadline.
LIBRARY_READ_TIMEOUT_S = 8.0
_LIBRARY_READS = frozenset(
    {
        "ai_search",
        "browse",
        "get",
        "get_all",
        "get_favorite_ids",
        "get_track_info",
        "letter_index",
        "list_favorite",
        "list_filter_values",
        "playlist_user_list",
        "search",
        "tracks_to_add",
    }
)

# From the class body, since typing's __protocol_attrs__ is 3.12+ only.
_PROTOCOL_METHODS = tuple(
    name for name in vars(InputModule) if not name.startswith("_")
)


class CallBudgetExceeded(TimeoutError):
    """A module's call was given up on when its budget ran out."""


class TimeLimitedInputModule:
    """Delegating proxy that applies the per-call budget to every async
    method of ``inner`` — the protocol methods bound in ``__init__`` and any
    other coroutine attribute reached through ``__getattr__``. Sync
    attributes pass through unchanged.

    Also the gate that unloading the module closes: a reference handed out
    earlier — to the suggestions engine, to a request mid-flight — keeps
    pointing here, and once closed every call through it is refused as the
    source being unavailable, while :meth:`drain` waits for the calls that
    were already under way.
    """

    def __init__(self, inner: InputModule, label: str,
                 timeout_s: float | None = None):
        self._inner = inner
        self._label = label
        self._timeout_s = timeout_s
        self._closed = False
        self._in_flight = 0
        self._idle = asyncio.Event()
        self._idle.set()
        # Bind protocol members on the instance (see module docstring).
        for name in _PROTOCOL_METHODS:
            attr = getattr(inner, name, None)
            if attr is None:
                continue
            bound = self._budgeted(attr, name) if inspect.iscoroutinefunction(attr) else attr
            setattr(self, name, bound)

    def _budgeted(self, attr, name):
        if name == "get_track_source":
            timeout_s = TRACK_SOURCE_TIMEOUT_S
        elif self._timeout_s is not None:
            timeout_s = self._timeout_s
        elif self._label == "localfiles" and name in _LIBRARY_READS:
            timeout_s = LIBRARY_READ_TIMEOUT_S
        else:
            timeout_s = PLUGIN_CALL_TIMEOUT_S

        @functools.wraps(attr)
        async def timed(*args, **kwargs):
            if self._closed:
                raise SourceUnavailableError(f"{self._title()} is restarting")
            self._in_flight += 1
            self._idle.clear()
            budget = asyncio.timeout(timeout_s)
            try:
                async with budget:
                    return await attr(*args, **kwargs)
            except TimeoutError:
                if not budget.expired():
                    raise  # The module's own shorter timeout.
                logger.warning(
                    "%s.%s exceeded the %.0fs per-call budget",
                    self._label, name, timeout_s,
                )
                raise CallBudgetExceeded(
                    f"{self._label}.{name} exceeded the "
                    f"{timeout_s:.0f}s per-call budget"
                ) from None
            finally:
                self._in_flight -= 1
                if self._in_flight == 0:
                    self._idle.set()

        return timed

    def _title(self) -> str:
        try:
            return self._inner.display_name()
        except Exception:  # noqa: BLE001 — a name for a message, from a module on its way out
            return self._label

    def close(self) -> None:
        """Refuse every call from now on; calls already under way finish."""
        self._closed = True

    async def drain(self, timeout_s: float) -> bool:
        """Wait for the calls under way to finish.

        @return False when some were still running at the deadline.
        """
        try:
            await asyncio.wait_for(self._idle.wait(), timeout_s)
        except asyncio.TimeoutError:
            return False
        return True

    @property
    def wrapped(self) -> InputModule:
        """The module underneath, for a caller that has to inspect its class
        rather than call it. The delegates bound in ``__init__`` stand in
        front of the wrapped class, so ``type(proxy)`` says nothing about
        what the module actually implements."""
        return self._inner

    def __getattr__(self, name):
        # Attributes beyond the InputModule protocol (e.g. get_indexer_status,
        # which the server calls via hasattr) aren't bound in __init__, so they
        # arrive here. Budget them too if they're coroutine functions — every
        # async call path stays under the limit, not just the protocol ones.
        attr = getattr(self._inner, name)
        if inspect.iscoroutinefunction(attr):
            return self._budgeted(attr, name)
        return attr
