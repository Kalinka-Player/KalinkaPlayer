"""The shared connection runs a statement in the caller's thread only while
it holds the write lock, when nothing it runs can wait for the lock."""

import asyncio
import sqlite3
import threading

import pytest

from kalinka_plugin_localfiles.db_connection import SharedSqlite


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
    assert threads["COMMIT"] != here
    assert threads["SELECT * FROM notes"] != here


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
