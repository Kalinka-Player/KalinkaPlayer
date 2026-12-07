"""Shared test setup: no MusicBrainz pacing, and no network beyond loopback.

The MusicBrainz client paces real request starts a second apart; tests call
it with stubs, so the pacing would only add dead wall-clock (seconds per
test that exercises a multi-request match). Zero it for the suite — the
pacing logic itself is covered explicitly in ``test_mb_pacing.py``.
"""

import contextlib
import errno
import ipaddress
import socket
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
def musicbrainz_refusals(request, monkeypatch):
    """Fails a test, by name, at its first unstubbed MusicBrainz request
    instead of letting it ask musicbrainz.org. ``_safe_read`` sends every
    musicbrainzngs request and would retry a 5xx eight times. ``pytest.fail``
    raises a BaseException, which the plugins' ``except Exception`` around
    each call cannot swallow; a call made in a background task, whose
    exception nobody awaits, fails the test at teardown instead. Yields the
    refusals, so a test of the guard can take its own back."""
    test = request.node.nodeid
    refused = []

    def refuse(opener, req, *args, **kwargs):
        refused.append(f"{req.get_method()} {req.get_full_url()}")
        pytest.fail(f"{test} sent an unpatched MusicBrainz request: {refused[-1]}")

    # Unset, _mb_request raises a UsageError the plugins swallow before _safe_read.
    if not musicbrainzngs.musicbrainz._useragent:
        monkeypatch.setattr(musicbrainzngs.musicbrainz, "_useragent", "kalinka-tests/0")
    monkeypatch.setattr(musicbrainzngs.musicbrainz, "_safe_read", refuse)
    yield refused
    if refused:
        pytest.fail(f"{test} sent unpatched MusicBrainz requests: {refused}")


def _on_this_machine(host) -> bool:
    if host in (None, "", "localhost"):
        return True
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    # Before 3.13, ::ffff:127.0.0.1 is not is_loopback.
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_unspecified


@pytest.fixture(autouse=True)
def network_refusals(request, monkeypatch):
    """Refuses a name lookup, connection or datagram beyond loopback as an
    offline machine would, and fails the test at teardown naming it and each
    one: a call to Wikidata, Deezer or any other service a test left
    unstubbed must not reach it, even where the plugin swallows the refusal.
    Yields the refusals, so a test of the guard can take its own back."""
    attempts = []
    getaddrinfo = socket.getaddrinfo
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    sendto = socket.socket.sendto
    sendmsg = socket.socket.sendmsg

    def outside(sock, address):
        inet = sock.family in (socket.AF_INET, socket.AF_INET6)
        return inet and not _on_this_machine(address[0])

    def refuse_lookup(host, *args, **kwargs):
        if isinstance(host, bytes):
            host = host.decode()
        if not _on_this_machine(host):
            attempts.append(f"lookup of {host}")
            raise socket.gaierror(socket.EAI_NONAME, "no network in tests")
        return getaddrinfo(host, *args, **kwargs)

    def refuse_connect(sock, address):
        if outside(sock, address):
            attempts.append(f"connection to {address}")
            raise OSError(errno.ENETUNREACH, "no network in tests")
        return connect(sock, address)

    def refuse_connect_ex(sock, address):
        if outside(sock, address):
            attempts.append(f"connection to {address}")
            return errno.ENETUNREACH
        return connect_ex(sock, address)

    def refuse_datagram(sock, address):
        if outside(sock, address):
            attempts.append(f"datagram to {address}")
            raise OSError(errno.ENETUNREACH, "no network in tests")

    def refuse_sendto(sock, data, *rest):
        refuse_datagram(sock, rest[-1])
        return sendto(sock, data, *rest)

    # sendmsg(buffers, ancdata, flags, address): a connected socket has no address.
    def refuse_sendmsg(sock, buffers, *rest):
        if len(rest) > 2:
            refuse_datagram(sock, rest[2])
        return sendmsg(sock, buffers, *rest)

    monkeypatch.setattr(socket, "getaddrinfo", refuse_lookup)
    monkeypatch.setattr(socket.socket, "connect", refuse_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse_connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", refuse_sendto)
    monkeypatch.setattr(socket.socket, "sendmsg", refuse_sendmsg)
    yield attempts
    if attempts:
        pytest.fail(
            f"{request.node.nodeid} was refused network beyond loopback: {attempts}"
        )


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
