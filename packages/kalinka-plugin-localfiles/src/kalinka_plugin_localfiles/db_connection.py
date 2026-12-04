"""Connections to the library database.

Every class that reads or writes it inherits :class:`LibraryDb`, and each
of its calls opens a connection of its own — unless the calling task is
inside :func:`shared_connection` for the same database, where they all
reuse one. Opening one costs about a millisecond, and indexing a new file
makes more than a dozen calls. There :func:`in_one_transaction` can also
make several calls one transaction, committed once.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar
from types import MappingProxyType
from typing import (
    Any,
    AsyncContextManager,
    AsyncIterator,
    Awaitable,
    Callable,
    List,
    Mapping,
    Optional,
    TypeVar,
    Union,
)

import aiosqlite

from .worker_utils import retry_on_locked, single_attempts

_T = TypeVar("_T")


class _Shared:
    """A connection :func:`shared_connection` lends, one call at a time, or
    to one task for the whole of a transaction."""

    __slots__ = ("_conn", "_lock", "_holder", "_writer")

    def __init__(self, conn: SharedSqlite):
        self._conn = conn
        self._lock = asyncio.Lock()
        self._holder: Optional[asyncio.Task] = None
        self._writer: Optional[asyncio.Task] = None

    def turn(self) -> _Turn:
        return _Turn(self)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Hold the connection for the current task's calls until the block
        ends, as one transaction, committed then or rolled back on an
        exception."""
        task = asyncio.current_task()
        if task in (self._holder, self._writer):
            raise RuntimeError(
                "a library-database transaction was begun while its task "
                "holds the shared connection"
            )
        async with self._lock, _calling(self._conn) as call:
            await self._conn.begin_immediate()
            self._writer = task
            try:
                yield
            finally:
                self._writer = None
            await call.commit()


class _Turn:
    """One call's turn at a :class:`_Shared` connection. A class rather than
    a generator, since every library call takes one."""

    __slots__ = ("_shared", "_locked", "_call")

    def __init__(self, shared: _Shared):
        self._shared = shared

    async def __aenter__(self) -> LibraryConnection:
        shared = self._shared
        task = asyncio.current_task()
        if shared._holder is task:
            raise RuntimeError(
                "a library-database call was made while its caller holds the "
                "shared connection, and would wait for it forever"
            )
        part_of_transaction = shared._writer is task
        # The task's own transaction already holds the lock.
        self._locked = not part_of_transaction
        if self._locked:
            await shared._lock.acquire()
        shared._holder = task
        self._call = LibraryConnection(shared._conn, part_of_transaction)
        return self._call

    async def __aexit__(self, *exc_info: Any) -> None:
        try:
            await self._call._release()
        finally:
            self._shared._holder = None
            if self._locked:
                self._shared._lock.release()


_shared: ContextVar[Mapping[str, _Shared]] = ContextVar(
    "shared_library_connections", default=MappingProxyType({})
)


@functools.lru_cache(maxsize=64)
def _key(db_path: Union[str, os.PathLike]) -> str:
    """One spelling per database file: the classes keep the configured path
    as a string or as a resolved ``Path``. Resolved once per spelling, since
    every call looks it up and the library's database does not move."""
    return os.path.realpath(os.path.expanduser(os.fspath(db_path)))


_LIBRARY_PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA busy_timeout=5000",
    # In WAL a crash can lose only the newest commits, and the library redoes that work itself.
    "PRAGMA synchronous=NORMAL",
)


async def apply_library_pragmas(executor: Any) -> None:
    """Set up a connection to the library database as every one is: WAL,
    a five-second wait for the write lock, and a sync at checkpoints rather
    than at every commit.

    ``executor`` is an aiosqlite connection or cursor; each pragma's answer
    is read, so no unread row is left to fail a later commit.
    """
    for pragma in _LIBRARY_PRAGMAS:
        result = await executor.execute(pragma)
        await result.fetchall()


@asynccontextmanager
async def _connected(db_path: str) -> AsyncIterator[aiosqlite.Connection]:
    async with aiosqlite.connect(db_path, timeout=5.0) as conn:
        await apply_library_pragmas(conn)
        yield conn


class _SharedCursor:
    """A cursor of :class:`SharedSqlite`, run as its connection runs it."""

    __slots__ = ("_owner", "_cursor")

    def __init__(self, owner: SharedSqlite, cursor: sqlite3.Cursor):
        self._owner = owner
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> Optional[int]:
        return self._cursor.lastrowid

    async def execute(self, *args: Any) -> _SharedCursor:
        await self._owner._run(self._cursor.execute, *args)
        return self

    async def executemany(self, *args: Any) -> _SharedCursor:
        await self._owner._run(self._cursor.executemany, *args)
        return self

    async def fetchone(self) -> Any:
        return await self._owner._run(self._cursor.fetchone)

    async def fetchall(self) -> List[Any]:
        return await self._owner._run(self._cursor.fetchall)

    async def close(self) -> None:
        await self._owner._run(self._cursor.close)


class SharedSqlite:
    """The connection :func:`shared_connection` lends.

    Each statement runs on the connection's own thread, as aiosqlite runs
    it, since outside a write transaction any statement may wait out
    ``busy_timeout`` for the write lock. Between :meth:`begin_immediate`
    and the commit or rollback the connection holds that lock, nothing it
    runs can wait for it, and its statements run in the caller's thread
    instead: a scan writing a batch of files makes hundreds of them, and a
    trip to a thread and back costs more than most of them do. The commit
    goes to the thread again, since it may checkpoint the log.

    A caller cancelled while its statement runs on the thread waits for it
    to end all the same, so no other statement runs beside it and the
    connection is never lent on mid-statement.

    @note Used by one task at a time, as :class:`_Shared` lends it.
    """

    __slots__ = ("_conn", "_locked", "_thread")

    def __init__(self, conn: sqlite3.Connection, thread: ThreadPoolExecutor):
        self._conn = conn
        self._locked = False
        self._thread: Optional[ThreadPoolExecutor] = thread

    @classmethod
    async def connect(cls, db_path: str) -> SharedSqlite:
        thread = ThreadPoolExecutor(1, thread_name_prefix="library-db")
        try:
            conn = await _outlasting(
                asyncio.get_running_loop().run_in_executor(
                    thread,
                    functools.partial(
                        sqlite3.connect, db_path, timeout=5.0, check_same_thread=False
                    ),
                )
            )
        except BaseException:
            thread.shutdown(wait=False)
            raise
        return cls(conn, thread)

    async def _on_thread(self, fn: Callable[..., _T], *args: Any) -> _T:
        if self._thread is None:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        return await _outlasting(
            asyncio.get_running_loop().run_in_executor(self._thread, fn, *args)
        )

    async def _run(self, fn: Callable[..., _T], *args: Any) -> _T:
        if self._locked:
            return fn(*args)
        return await self._on_thread(fn, *args)

    @property
    def row_factory(self) -> Any:
        return self._conn.row_factory

    @row_factory.setter
    def row_factory(self, factory: Any) -> None:
        self._conn.row_factory = factory

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    @property
    def total_changes(self) -> int:
        return self._conn.total_changes

    async def begin_immediate(self) -> None:
        """Take the write lock, waiting out ``busy_timeout`` for it; a read
        upgraded to a write later would fail at once instead."""
        try:
            await self._on_thread(self._conn.execute, "BEGIN IMMEDIATE")
        finally:
            self._locked = self._conn.in_transaction

    async def cursor(self) -> _SharedCursor:
        return _SharedCursor(self, self._conn.cursor())

    async def execute(self, *args: Any) -> _SharedCursor:
        return _SharedCursor(self, await self._run(self._conn.execute, *args))

    async def executemany(self, *args: Any) -> _SharedCursor:
        return _SharedCursor(self, await self._run(self._conn.executemany, *args))

    async def commit(self) -> None:
        try:
            await self._on_thread(self._conn.commit)
        finally:
            self._locked = self._conn.in_transaction

    async def rollback(self) -> None:
        try:
            await self._run(self._conn.rollback)
        finally:
            self._locked = self._conn.in_transaction

    async def enable_load_extension(self, enabled: bool) -> None:
        await self._run(self._conn.enable_load_extension, enabled)

    async def load_extension(self, path: str) -> None:
        await self._run(self._conn.load_extension, path)

    async def close(self) -> None:
        if self._thread is None:
            return
        try:
            await self._on_thread(self._conn.close)
        finally:
            self._thread.shutdown(wait=False)
            self._thread = None


async def _outlasting(future: asyncio.Future) -> _T:
    """What ``future`` gives; a caller cancelled meanwhile is cancelled
    only once it has ended, since the thread runs it regardless."""
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([future])
        raise


@asynccontextmanager
async def _shared_sqlite(db_path: str) -> AsyncIterator[SharedSqlite]:
    conn = await SharedSqlite.connect(db_path)
    try:
        await apply_library_pragmas(conn)
        yield conn
    finally:
        await conn.close()


@asynccontextmanager
async def shared_connection(
    db_path: Union[str, os.PathLike],
) -> AsyncIterator[None]:
    """Let the library-database calls the current task makes inside this
    block reuse one connection, closed when the block ends.

    Each call still leaves the database as a connection of its own would on
    closing (see :class:`LibraryConnection`), and calls from tasks gathered
    inside the block take turns. Between calls the connection holds neither
    a transaction nor a read, so it neither locks out nor holds back the
    other processes that write the library — except during
    :func:`in_one_transaction`. A block inside another for the same database
    reuses the outer one.

    @note A task started inside the block must finish inside it, since it
        shares the connection the block closes.
    """
    key = _key(db_path)
    if key in _shared.get():
        yield
        return
    async with _shared_sqlite(key) as conn:
        token = _shared.set(
            MappingProxyType({**_shared.get(), key: _Shared(conn)})
        )
        try:
            yield
        finally:
            _shared.reset(token)


@retry_on_locked
async def in_one_transaction(
    db_path: Union[str, os.PathLike], work: Callable[[], Awaitable[_T]]
) -> _T:
    """Make the library-database calls ``work`` makes one transaction, on
    the connection :func:`shared_connection` lends for ``db_path``.

    What the calls commit is committed together once ``work`` returns: one
    sync to disk rather than one per call, and a crash keeps all of it or
    none. If ``work`` raises, all of it is rolled back. A locked database
    rolls it back too, and ``work`` is run again from the start, so it must
    be safe to run twice; each call inside is tried once.

    The write lock is taken as the transaction begins and kept until it
    ends, so every other writer of the library waits for ``work``: it should
    make database calls only, with every file or network read done before.

    @return What ``work`` returns.
    @raise RuntimeError Outside :func:`shared_connection` for ``db_path``,
        or inside another transaction.
    @note Calls from other tasks wait for the transaction to end, so
        ``work`` must not wait for any of them.
    """
    shared = _shared.get().get(_key(db_path))
    if shared is None:
        raise RuntimeError(
            "a library-database transaction needs shared_connection for its "
            "database"
        )
    async with shared.transaction():
        with single_attempts():
            return await work()


class _Opening:
    """A cursor being opened for a :class:`LibraryConnection`, recorded once
    it is — awaited or entered with ``async with``, as aiosqlite's own
    result is."""

    __slots__ = ("_result", "_cursors", "_cursor")

    def __init__(self, result: Any, cursors: List[Any]):
        self._result = result
        self._cursors = cursors

    def __await__(self):
        return self._open().__await__()

    async def _open(self) -> Any:
        cursor = await self._result
        self._cursors.append(cursor)
        return cursor

    async def __aenter__(self) -> Any:
        self._cursor = await self._open()
        return self._cursor

    async def __aexit__(self, *exc_info) -> None:
        await self._cursor.close()


class LibraryConnection:
    """A connection as one call sees it.

    Letting go closes every cursor the call opened and rolls back what it
    left uncommitted, which is what closing a connection of its own would
    do. A cursor left part-way through its rows holds a read snapshot until
    it is closed, and an open transaction would be committed by the next
    call's commit. A call inside :func:`in_one_transaction` leaves both the
    commit and the rollback to the transaction.

    @note Only what the library's calls use is offered — no ``close``, which
        would take a shared connection away from the rest of the scan.
    """

    __slots__ = ("_conn", "_cursors", "_part_of_transaction")

    def __init__(
        self,
        conn: Union[aiosqlite.Connection, SharedSqlite],
        part_of_transaction: bool = False,
    ):
        self._conn = conn
        self._cursors: List[Any] = []
        self._part_of_transaction = part_of_transaction

    @property
    def row_factory(self) -> Any:
        return self._conn.row_factory

    @row_factory.setter
    def row_factory(self, factory: Any) -> None:
        self._conn.row_factory = factory

    def cursor(self) -> _Opening:
        return _Opening(self._conn.cursor(), self._cursors)

    def execute(self, *args: Any) -> _Opening:
        return _Opening(self._conn.execute(*args), self._cursors)

    def executemany(self, *args: Any) -> _Opening:
        return _Opening(self._conn.executemany(*args), self._cursors)

    async def commit(self) -> None:
        if not self._part_of_transaction:
            await self._conn.commit()

    async def enable_load_extension(self, enabled: bool) -> None:
        await self._conn.enable_load_extension(enabled)

    async def load_extension(self, path: str) -> None:
        await self._conn.load_extension(path)

    async def _release(self) -> None:
        try:
            for cursor in self._cursors:
                await cursor.close()
        finally:
            try:
                if self._conn.in_transaction and not self._part_of_transaction:
                    await self._conn.rollback()
            finally:
                self._conn.row_factory = None


@asynccontextmanager
async def _calling(
    conn: Union[aiosqlite.Connection, SharedSqlite],
    part_of_transaction: bool = False,
) -> AsyncIterator[LibraryConnection]:
    call = LibraryConnection(conn, part_of_transaction)
    try:
        yield call
    finally:
        await call._release()


class LibraryDb:
    """Base for the classes that read and write the library database at
    ``db_path``, which each sets as it is constructed.

    @note A method must not call another while it holds its connection:
        inside :func:`shared_connection` the second raises ``RuntimeError``
        rather than wait for the first to let go.
    """

    db_path: Union[str, os.PathLike]

    def _open(self) -> AsyncContextManager[LibraryConnection]:
        """A connection for one call, opened for it or lent by
        :func:`shared_connection`."""
        shared = _shared.get().get(_key(self.db_path))
        if shared is None:
            return _own_call(self.db_path)
        return shared.turn()


@asynccontextmanager
async def _own_call(db_path: Union[str, os.PathLike]) -> AsyncIterator[LibraryConnection]:
    async with _connected(db_path) as conn, _calling(conn) as call:
        yield call
