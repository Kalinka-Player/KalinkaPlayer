"""The release check's waits, run out when a test says rather than in real time."""

import asyncio

from kalinka_server import update_check


class ReleaseCheckClock:
    """Stands in for the release check's wait between ticks: records how long
    each would have lasted and lets it run out on :meth:`lapse`; a wake still
    ends it at once."""

    def __init__(self, monkeypatch):
        self.waits: list[float] = []
        self._timer: asyncio.Timeout | None = None
        monkeypatch.setattr(update_check, "_woken_within", self._woken_within)

    async def _woken_within(self, woken: asyncio.Event, seconds: float) -> bool:
        self.waits.append(seconds)
        try:
            async with asyncio.timeout(None) as self._timer:
                await woken.wait()
        except TimeoutError:
            return False
        finally:
            self._timer = None
        return True

    async def waiting(self, count: int) -> None:
        """Until the check has begun its ``count``-th wait."""
        async with asyncio.timeout(2):
            while len(self.waits) < count:
                await asyncio.sleep(0.01)

    def lapse(self) -> None:
        """Run the current wait out, as its time would."""
        assert self._timer is not None
        self._timer.reschedule(asyncio.get_running_loop().time())
