"""Shared test setup: no MusicBrainz pacing, and no real MusicBrainz requests.

The MusicBrainz client paces real request starts a second apart; tests call
it with stubs, so the pacing would only add dead wall-clock (seconds per
test that exercises a multi-request match). Zero it for the suite — the
pacing logic itself is covered explicitly in ``test_mb_pacing.py``.
"""

import contextlib
import sqlite3

import aiosqlite
import musicbrainzngs.musicbrainz
import pytest

from kalinka_plugin_localfiles.db_connection import SharedSqlite
from kalinka_plugin_localfiles.enricher import mb_client


@pytest.fixture(autouse=True)
def _no_musicbrainz_pacing(monkeypatch):
    monkeypatch.setattr(mb_client._pacer, "_min_interval", 0.0)


@pytest.fixture(autouse=True)
def _no_musicbrainz_requests(monkeypatch):
    """Fails a test whose MusicBrainz call was left unstubbed instead of
    letting it ask musicbrainz.org. ``pytest.fail`` raises a BaseException,
    which the plugins' ``except Exception`` around each call cannot swallow;
    a call made in a background task, whose exception nobody awaits, fails
    the test at teardown instead."""
    refused = []

    def refuse(path, *args, **kwargs):
        refused.append(f"{path} {kwargs.get('args')}")
        pytest.fail(f"unpatched MusicBrainz request: {refused[-1]}")

    monkeypatch.setattr(musicbrainzngs.musicbrainz, "_mb_request", refuse)
    yield
    if refused:
        pytest.fail(f"unpatched MusicBrainz requests: {refused}")


@pytest.fixture
def opened(monkeypatch):
    """Every library-database connection opened while the test runs, a
    call's own or a shared one."""
    connections = []
    connect = aiosqlite.connect
    connect_shared = SharedSqlite.connect

    def counting(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    async def counting_shared(db_path):
        connection = await connect_shared(db_path)
        connections.append(connection)
        return connection

    monkeypatch.setattr(aiosqlite, "connect", counting)
    monkeypatch.setattr(SharedSqlite, "connect", counting_shared)
    return connections


@pytest.fixture
def write_locked():
    """Holds a library database's write lock for a block, as another worker
    in the middle of a transaction does. A call that only reads goes through
    meanwhile; one that writes waits, then fails as locked."""

    @contextlib.contextmanager
    def hold(db_path):
        connection = sqlite3.connect(db_path, isolation_level=None)
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            connection.execute("ROLLBACK")
            connection.close()

    return hold
