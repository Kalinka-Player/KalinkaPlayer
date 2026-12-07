"""The play queue as the app follows it: /queue/ws, one JSON event per text
frame, the first a replay of the whole queue state. The app's transport
controls send their commands back over the same socket, and so does this.
"""

from __future__ import annotations

import contextlib
import json
import time
from typing import Any, Optional

from websockets.sync.client import connect

_CONNECT_TIMEOUT_S = 30.0
_PLAYBACK_TIMEOUT_S = 30.0


def _describe(playback: dict) -> str:
    state, index = playback.get("state"), playback.get("index")
    return f"{state} #{index} at {playback.get('position')} ms"


class QueueEvents:
    def __init__(self, base_url: str) -> None:
        self._url = base_url.replace("http://", "ws://", 1) + "/queue/ws"
        self._link = contextlib.ExitStack()
        self._ws = None
        self.replay: Optional[dict] = None

    def __enter__(self) -> "QueueEvents":
        self._ws = self._link.enter_context(
            connect(self._url, open_timeout=_CONNECT_TIMEOUT_S, max_queue=None)
        )
        try:
            self.replay = self._receive(_CONNECT_TIMEOUT_S)["state"]
        except BaseException:
            self._link.close()
            raise
        return self

    def __exit__(self, *exc_info) -> None:
        self._link.close()

    def send(self, command: str, **fields: Any) -> None:
        self._ws.send(json.dumps({"command": command, **fields}))

    def await_playback(
        self,
        state: str,
        *,
        index: Optional[int] = None,
        from_ms: int = 0,
        timeout: float = _PLAYBACK_TIMEOUT_S,
    ) -> dict:
        """The first playback state from here on that is ``state``, at
        ``index`` when given, and ``from_ms`` or further into the track.
        Whatever arrives before it is passed over."""
        deadline = time.monotonic() + timeout
        seen: list[str] = []
        while True:
            try:
                event = self._receive(deadline - time.monotonic())
            except TimeoutError:
                at = "any index" if index is None else f"#{index}"
                raise AssertionError(
                    f"no {state} at {at} from {from_ms} ms within {timeout:.0f}s; "
                    f"playback went: {', '.join(seen) or 'nowhere'}"
                ) from None
            if event.get("event_type") != "state_changed":
                continue
            playback = event["state"]
            seen.append(_describe(playback))
            if (
                playback.get("state") == state
                and (index is None or playback.get("index") == index)
                and (playback.get("position") or 0) >= from_ms
            ):
                return playback

    def _receive(self, timeout: float) -> dict:
        if timeout <= 0:
            raise TimeoutError
        return json.loads(self._ws.recv(timeout=timeout))
