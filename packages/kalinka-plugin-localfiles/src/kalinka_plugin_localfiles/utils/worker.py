"""Blocking filesystem calls that must not hold up the server at shutdown."""

import threading
from concurrent.futures import Future
from typing import Callable, TypeVar

_T = TypeVar("_T")


def in_thread(name: str, work: Callable[[], _T]) -> Future[_T]:
    """Run on a daemon thread outside asyncio's shared executor."""
    outcome: Future[_T] = Future()

    def run() -> None:
        if not outcome.set_running_or_notify_cancel():
            return
        try:
            outcome.set_result(work())
        except BaseException as e:
            outcome.set_exception(e)

    threading.Thread(target=run, name=name, daemon=True).start()
    return outcome
