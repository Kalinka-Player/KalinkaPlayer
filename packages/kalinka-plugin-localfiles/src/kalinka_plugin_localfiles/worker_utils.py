"""Shared utilities for long-lived subprocess workers."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import gc
import inspect
import logging
import logging.handlers
import multiprocessing
import os
import queue
import random
import sqlite3
from contextvars import ContextVar
from typing import Awaitable, Callable, Iterator, List, Optional, Sequence, TypeVar

logger = logging.getLogger(__name__.split(".")[-1])


def configure_worker_logging(logger_queue: multiprocessing.Queue) -> None:
    """Forward worker logs, suppressing SMB packet dumps at their source.

    QueueHandler formats records before sending them. Filtering only in the
    parent is too late: SMB DEBUG records render entire audio packets as hex
    while holding the handler lock, blocking unrelated metadata requests.
    Spawned workers must set these levels themselves, even when the parent's
    loggers already suppress the protocol chatter. ``spnego`` is held back
    for a harder reason: its DEBUG records carry the share login exchange,
    which must not be formatted anywhere, dropped later or not.
    """
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)
    root.setLevel(logging.DEBUG)
    for name in ("smbprotocol", "smbclient", "spnego"):
        logging.getLogger(name).setLevel(logging.WARNING)
    root.addHandler(logging.handlers.QueueHandler(logger_queue))


# ---------------------------------------------------------------------------
# SQLite "database is locked" retry
# ---------------------------------------------------------------------------
#
# The localfiles workers (indexer, enricher, searcher, embedder) run as
# separate processes that all write the *same* SQLite file. WAL permits one
# writer at a time, so during a burst — e.g. every scheduled scan cycle wakes
# several workers at once — a writer can wait past ``busy_timeout`` and surface
# ``sqlite3.OperationalError: database is locked``. Reopening a fresh
# connection/transaction and trying again clears the vast majority of these.

# How many times an operation is attempted in total (initial try + retries).
_DB_LOCK_ATTEMPTS = 3
# Base backoff; the per-attempt cap grows exponentially from here.
_DB_LOCK_BASE_DELAY = 0.05
# Upper bound on any single backoff wait.
_DB_LOCK_MAX_DELAY = 1.0

_single_attempts: ContextVar[bool] = ContextVar(
    "db_lock_single_attempts", default=False
)


def _is_locked_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()


@contextlib.contextmanager
def single_attempts() -> Iterator[None]:
    """Have every ``retry_on_locked`` function the current task calls inside
    this block try once, leaving a lock to the caller: the calls are one
    transaction, which retrying one of them could not restart."""
    token = _single_attempts.set(True)
    try:
        yield
    finally:
        _single_attempts.reset(token)


def retry_on_locked(fn):
    """Wrap an async DB method so it retries on ``database is locked``.

    Tries at most ``_DB_LOCK_ATTEMPTS`` times. Backoff is exponential with
    *full jitter* (``random.uniform(0, cap)``) so the contending workers don't
    resynchronise and collide again on the same retry tick. Any non-lock error
    — or exhausting the attempts — re-raises immediately. Inside
    :func:`single_attempts` it tries once.
    """

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if _single_attempts.get():
            return await fn(*args, **kwargs)
        for attempt in range(1, _DB_LOCK_ATTEMPTS + 1):
            try:
                return await fn(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if not _is_locked_error(exc) or attempt == _DB_LOCK_ATTEMPTS:
                    raise
                cap = min(_DB_LOCK_MAX_DELAY, _DB_LOCK_BASE_DELAY * 2 ** (attempt - 1))
                delay = random.uniform(0, cap)
                logger.warning(
                    "%s: database is locked (attempt %d/%d), retrying in %.3fs",
                    fn.__qualname__,
                    attempt,
                    _DB_LOCK_ATTEMPTS,
                    delay,
                )
                await asyncio.sleep(delay)

    return wrapper


def retry_db_locked(cls):
    """Class decorator: wrap every public async method with ``retry_on_locked``.

    Only public (non ``_``-prefixed) coroutine methods are wrapped — these hold
    a connection for their own call only, via ``_open()``, which discards what
    a failed attempt left uncommitted, so a retry starts clean even on a
    connection a scan shares. Inside ``db_connection.in_one_transaction`` it
    would not, so there the transaction is retried whole instead. Internal
    helpers (including the ``_open`` context manager and any method handed an
    existing connection) are left untouched.
    """
    for name, member in list(vars(cls).items()):
        if name.startswith("_"):
            continue
        if inspect.iscoroutinefunction(member):
            setattr(cls, name, retry_on_locked(member))
    return cls


_Item = TypeVar("_Item")
_Result = TypeVar("_Result")


async def map_bounded(
    items: Sequence[_Item],
    work: Callable[[_Item], Awaitable[_Result]],
    limit: int,
) -> List[_Result]:
    """``work`` over every item, at most ``limit`` at a time, the results
    in the items' order. The first failure cancels what is still running
    and is raised as it was."""
    results: List[_Result] = [None] * len(items)  # type: ignore[list-item]
    pending = iter(enumerate(items))

    async def worker() -> None:
        for index, item in pending:
            results[index] = await work(item)

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(max(limit, 1), len(items))):
                group.create_task(worker())
    except BaseExceptionGroup as failed:
        raise failed.exceptions[0] from None
    return results


def stage_status(
    total: int, done: int, failed: int = 0, in_progress: int = 0
) -> dict:
    """One stage entry of ``get_indexer_status()`` — the fixed shape the
    client's StageStatus model parses. Shared by the indexing, enrichment
    and embedding producers so the wire format cannot drift between them.
    ``pending`` is derived: the four statuses always partition ``total``."""
    return {
        "total": total,
        "done": done,
        "pending": max(total - done - failed - in_progress, 0),
        "in_progress": in_progress,
        "failed": failed,
        "coverage_pct": round(100.0 * done / total, 1) if total else 0.0,
    }


# Background work waits for whatever runs at normal priority.
BACKGROUND_NICE = 10


def background_workers() -> int:
    """How many threads or processes the library's own work keeps busy at
    once: one per core this process may run on but one, which stays free
    for playback. A lower priority alone still has the renderer wait for a
    core each time it wakes while every core is busy."""
    affinity = getattr(os, "sched_getaffinity", None)
    cores = len(affinity(0)) if affinity else os.cpu_count() or 1
    return max(1, cores - 1)


def lower_priority() -> None:
    """Run this worker only on cores nothing at normal priority wants, the
    renderer and the server streaming to it among them. Under
    ``SCHED_IDLE`` a thread waking at normal priority takes the core at
    once; a lower nice value alone still has it wait for the worker's turn
    to end. What the worker answers, such as the embedder's encoding of
    search queries, waits too, but only while normal-priority work fills
    every core.

    Linux keeps a policy and a priority per thread, so this lowers every
    thread the worker has, including those its imports started (numpy's
    BLAS pool); a thread or a process started later takes its creator's.
    A worker calls it before starting its own threads. A thread already
    below this priority stays there.
    """
    try:
        threads = [int(name) for name in os.listdir("/proc/self/task")]
    except OSError as e:
        logger.warning("could not lower this worker's priority: %s", e)
        return
    refused: Optional[OSError] = None

    def lower(thread: int) -> None:
        if os.getpriority(os.PRIO_PROCESS, thread) < BACKGROUND_NICE:
            os.setpriority(os.PRIO_PROCESS, thread, BACKGROUND_NICE)

    def idle(thread: int) -> None:
        os.sched_setscheduler(thread, os.SCHED_IDLE, os.sched_param(0))

    for thread in threads:
        # Each step on its own: a refused SCHED_IDLE still leaves the nice value.
        for step in (lower, idle):
            try:
                step(thread)
            except ProcessLookupError:
                pass  # the thread ended since the listing
            except OSError as e:
                refused = e
    if refused is not None:
        logger.warning("could not lower this worker's priority: %s", refused)


@functools.cache
def _libc() -> Optional[ctypes.CDLL]:
    try:
        return ctypes.CDLL("libc.so.6", use_errno=True)
    except OSError:
        return None


# Linux prctl op for setting the kernel-level process name (visible as
# COMM in `ps -o comm`). Kernel truncates to 15 chars + NUL.
_PR_SET_NAME = 15


def set_proc_title(name: str) -> None:
    """Set the running process's ``comm`` (kernel-level name) so it
    shows up distinctly in ``ps`` / ``htop`` / ``top``.

    Without this, multiprocessing-spawned children inherit the parent's
    command line and command name, so ``ps -o comm`` shows five
    identical ``kalinka-server`` rows and it's impossible to tell at a
    glance which one is hot.

    Best-effort: silently no-ops on non-Linux or if libc isn't
    available — process naming is purely a diagnostic affordance and
    a failure here must never block worker startup.
    """
    if not name:
        return
    libc = _libc()
    if libc is None:
        return
    try:
        # Linux truncates to TASK_COMM_LEN-1 = 15 bytes anyway, but
        # being explicit avoids passing the rest into kernel space.
        libc.prctl(_PR_SET_NAME, name.encode("utf-8")[:15], 0, 0, 0)
    except Exception:  # noqa: BLE001 — diagnostic only
        pass


def _malloc_trim():
    return getattr(_libc(), "malloc_trim", None)


def release_freed_memory() -> None:
    """Collect garbage and give the heap memory it frees back to the OS.

    glibc keeps freed blocks for reuse, so a process that drops a model stays
    as large as it was with the model loaded until ``malloc_trim`` runs. Where
    libc has no ``malloc_trim`` only the collection happens.
    """
    gc.collect()
    trim = _malloc_trim()
    if trim is not None:
        trim(0)


def nudge(nudge_queue: Optional[multiprocessing.Queue]) -> None:
    """Best-effort wake-up for a sibling worker's interruptible sleep.

    Losing a nudge only costs waiting out the poll interval, so a full or
    torn-down queue is ignored rather than propagated into the caller's own
    work loop.
    """
    if nudge_queue is None:
        return
    try:
        nudge_queue.put_nowait("nudge")
    except Exception:  # noqa: BLE001 — wake-ups are advisory
        pass


async def sleep_interruptible(
    duration: float,
    shutdown_event: asyncio.Event,
    nudge_queue: Optional[multiprocessing.Queue],
    label: str = "Worker",
) -> bool:
    """Sleep for *duration* seconds, waking early on shutdown or nudge.

    Returns True if woken by a nudge, False otherwise.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + duration
    while not shutdown_event.is_set():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        if nudge_queue is not None:
            try:
                nudge_queue.get_nowait()
                logger.debug("%s woken by nudge", label)
                return True
            except queue.Empty:
                pass
        await asyncio.sleep(min(1.0, remaining))
    return False
