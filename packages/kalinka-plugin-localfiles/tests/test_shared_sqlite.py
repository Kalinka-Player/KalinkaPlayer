"""The shared connection runs a statement in the caller's thread only while
it holds the write lock, when nothing it runs can wait for the lock, and on
its own thread otherwise, one statement at a time even when a caller is
cancelled."""

import asyncio
import sqlite3
import threading
import time

import pytest

from kalinka_plugin_localfiles.db_connection import (
    LibraryDb,
    SharedSqlite,
    in_one_transaction,
    shared_connection,
)


class _Notes(LibraryDb):
    def __init__(self, db_path):
        self.db_path = db_path

    async def count(self):
        async with self._open() as conn:
            cursor = await conn.execute("SELECT count(*) FROM notes")
            return (await cursor.fetchone())[0]


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "library.db"
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes (text TEXT)")
    return str(path)


@pytest.mark.asyncio
async def test_statements_holding_the_write_lock_stay_in_the_callers_thread(db_path):
    conn = await SharedSqlite.connect(db_path)
    try:
        here = threading.get_ident()
        seen = []
        conn._conn.set_trace_callback(lambda sql: seen.append((sql, threading.get_ident())))
        await conn.begin_immediate()
        await (await conn.execute("INSERT INTO notes VALUES ('a')")).close()
        await conn.commit()
        await (await conn.execute("SELECT * FROM notes")).close()
    finally:
        await conn.close()

    threads = dict(seen)
    assert threads["INSERT INTO notes VALUES ('a')"] == here
    assert threads["BEGIN IMMEDIATE"] != here
    assert threads["BEGIN IMMEDIATE"] == threads["COMMIT"] == threads["SELECT * FROM notes"]


@pytest.mark.asyncio
async def test_a_rollback_gives_the_lock_up(db_path):
    conn = await SharedSqlite.connect(db_path)
    try:
        await conn.begin_immediate()
        await (await conn.execute("INSERT INTO notes VALUES ('a')")).close()
        await conn.rollback()
        here = threading.get_ident()
        seen = []
        conn._conn.set_trace_callback(lambda sql: seen.append(threading.get_ident()))
        await (await conn.execute("SELECT * FROM notes")).close()
        assert seen and seen[0] != here
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_waiting_for_the_lock_leaves_the_loop_free(db_path):
    holder = sqlite3.connect(db_path, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    conn = await SharedSqlite.connect(db_path)
    try:
        waiting = asyncio.create_task(conn.begin_immediate())
        await asyncio.sleep(0.05)
        assert not waiting.done()
        holder.rollback()
        await asyncio.wait_for(waiting, 5)
        await conn.rollback()
    finally:
        holder.close()
        await conn.close()


@pytest.mark.asyncio
async def test_a_cancelled_caller_waits_for_its_statement_to_end(db_path):
    """Otherwise the next caller's statement would run beside it."""
    conn = await SharedSqlite.connect(db_path)
    ended = []

    def slow():
        time.sleep(0.3)
        ended.append(True)
        return 1

    conn._conn.create_function("slow", 0, slow)
    try:
        running = asyncio.create_task(conn.execute("SELECT slow()"))
        await asyncio.sleep(0.05)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert ended == [True]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_a_transaction_cancelled_while_it_waits_for_the_lock_leaves_none_held(
    db_path,
):
    holder = sqlite3.connect(db_path, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")

    async def work():
        raise AssertionError("ran without the lock it waited for")

    try:
        async with shared_connection(db_path):
            waiting = asyncio.create_task(in_one_transaction(db_path, work))
            await asyncio.sleep(0.05)
            waiting.cancel()
            asyncio.get_running_loop().call_later(0.2, holder.rollback)
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert await _Notes(db_path).count() == 0
        other = sqlite3.connect(db_path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        finally:
            other.close()
    finally:
        holder.close()


@pytest.mark.asyncio
async def test_total_changes_counts_the_rows_written(db_path):
    conn = await SharedSqlite.connect(db_path)
    try:
        await conn.begin_immediate()
        await (await conn.executemany("INSERT INTO notes VALUES (?)", [("a",), ("b",)])).close()
        await conn.commit()
        assert conn.total_changes == 2
    finally:
        await conn.close()
