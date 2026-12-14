"""A share that stops answering while a track plays from it.

Samba is held for a minute mid-track with the connections to it left open,
as a NAS that hangs does. Playback waits it out and carries on once the
share answers again, and the log a user would send for support says what
happened in a warning per connection it cost: nothing on this streamer
failed, so no error and no traceback.
"""

from __future__ import annotations

import logging
import threading
import time

import httpx

from waiting import wait_until

logger = logging.getLogger("system-test")

CONTENT = "/content/localfiles"

STALL_S = 60.0
#: What a renderer playing PCM asks for at a time.
RANGE_BYTES = 384_000
#: How soon a renderer asks for the next range, and again after a failure.
NEXT_RANGE_S = 0.5
RETRY_S = 1.0
START_TIMEOUT_S = 60.0
RESUME_TIMEOUT_S = 60.0
LOG_TIMEOUT_S = 10.0


class _Playback(threading.Thread):
    """Streams one track as a renderer does: range after range, from the
    start again at its end, and the same range again after a failure."""

    def __init__(self, base_url: str, path: str, content: bytes) -> None:
        super().__init__(name="playback", daemon=True)
        self._client = httpx.Client(base_url=base_url, timeout=STALL_S * 2)
        self._path = path
        self._content = content
        self._done = threading.Event()
        self.served: list[float] = []
        self.failures: list[str] = []

    def run(self) -> None:
        start = 0
        while not self._done.is_set():
            end = min(start + RANGE_BYTES, len(self._content)) - 1
            if self._fetch(start, end):
                self.served.append(time.monotonic())
                start = (end + 1) % len(self._content)
                self._done.wait(NEXT_RANGE_S)
            else:
                self._done.wait(RETRY_S)

    def served_since(self, moment: float) -> bool:
        return any(served > moment for served in self.served)

    def stop(self) -> None:
        self._done.set()
        self.join(STALL_S * 2)
        self._client.close()

    def _fetch(self, start: int, end: int) -> bool:
        try:
            response = self._client.get(
                self._path, headers={"Range": f"bytes={start}-{end}"}
            )
        except httpx.HTTPError as e:
            self.failures.append(f"{type(e).__name__}: {e}")
            return False
        if response.status_code != 206:
            self.failures.append(f"{response.status_code} for bytes {start}-{end}")
            return False
        if response.content != self._content[start : end + 1]:
            self.failures.append(f"other bytes than the file's {start}-{end}")
            return False
        return True


def test_playback_waits_out_a_share_that_stops_answering(
    kalinka, samba, planted, library
):
    track = planted.smb[0]
    path = f"{CONTENT}/{library[track.library_path]['id']}"
    playback = _Playback(kalinka.base_url, path, track.content)
    playback.start()
    try:
        wait_until(
            lambda: len(playback.served) >= 3,
            timeout=START_TIMEOUT_S,
            what="the track to play from the share",
            progress=lambda: f"failures: {playback.failures[-3:]}",
        )
        log_from = kalinka.log_size()
        logger.info("holding Samba for %.0f s", STALL_S)
        with samba.stalled():
            time.sleep(STALL_S)
        resumed = time.monotonic()
        wait_until(
            lambda: playback.served_since(resumed),
            timeout=RESUME_TIMEOUT_S,
            what="playback to carry on once the share answers",
            progress=lambda: f"failures: {playback.failures[-3:]}",
        )
        logger.info(
            "playback carried on %.1f s after the share did, after %d failed ranges",
            next(t for t in playback.served if t > resumed) - resumed,
            len(playback.failures),
        )
    finally:
        playback.stop()

    location = f"smb://127.0.0.1:{samba.port}"

    def silences() -> list[str]:
        return [
            text
            for level, text in kalinka.log_records(log_from)
            if level == "WARNING" and f" smb_transport: {location} sent nothing" in text
        ]

    def wrong() -> list[str]:
        return [
            text
            for level, text in kalinka.log_records(log_from)
            if level in ("ERROR", "CRITICAL") or "Traceback (most recent call" in text
        ]

    wait_until(
        lambda: silences() or wrong(),
        timeout=LOG_TIMEOUT_S,
        what="the server to log the share's silence",
    )
    assert not wrong(), "the server logged:\n" + "\n".join(wrong())
    assert silences(), f"no warning names {location}"
    logger.info("the server warned:\n%s", "\n".join(silences()))
