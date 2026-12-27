"""Shared test setup: no MusicBrainz pacing, and no download of its copy.

The MusicBrainz client paces real request starts a second apart; tests call
it with stubs, so the pacing would only add dead wall-clock (seconds per
test that exercises a multi-request match). Zero it for the suite — the
pacing logic itself is covered explicitly in ``test_mb_pacing.py``.
"""

import contextlib
import sqlite3

import aiosqlite
import pytest

from kalinka_plugin_localfiles.db_connection import SharedSqlite
from kalinka_plugin_localfiles.enricher import mb_client, mb_copy_keeper
from mb_copy import CopyBuilder
from mb_published import Published


@pytest.fixture(autouse=True)
def _no_musicbrainz_pacing(monkeypatch):
    monkeypatch.setattr(mb_client._pacer, "_min_interval", 0.0)


@pytest.fixture(autouse=True)
def _no_musicbrainz_copy(monkeypatch):
    """The real one is a download of 2 GB."""
    monkeypatch.setattr(mb_copy_keeper, "MANIFEST_URL", "http://127.0.0.1:1/none")


@pytest.fixture
def published(tmp_path):
    folder = tmp_path / "published"
    folder.mkdir()
    server = Published(folder)
    yield server
    server.close()


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home"
    folder.mkdir()
    return folder


@pytest.fixture
def copy_bytes(tmp_path):
    builder = CopyBuilder(tmp_path / "built.db")
    builder.artist(1, "Band")
    builder.close()
    return builder.path.read_bytes()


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
