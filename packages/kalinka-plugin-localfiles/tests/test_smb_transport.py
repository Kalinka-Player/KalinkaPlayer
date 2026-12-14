#!/usr/bin/env python3
"""Receiving SMB2 frames off a stream that may be broken.

What the transport owes a connection: no buffer sized from anything but a
well-formed header, and no frame lost to a timeout, which would leave the
next header to be read from the middle of a payload.
"""

import logging
import socket
import struct
import threading
import time
import tracemalloc
import uuid

import pytest
from smbprotocol.connection import Connection, Request, SMB2Echo
from smbprotocol.exceptions import SMBConnectionClosed
from smbprotocol.header import Commands, SMB2HeaderRequest

import kalinka_plugin_localfiles.storage.smb  # noqa: F401  installs FramedTcp
from kalinka_plugin_localfiles.storage.smb_transport import (
    FramedTcp,
    ServerSilent,
    SilentServerReport,
)

_MiB = 1024 * 1024
_WORKER_DIED = "SMB receive worker died (outstanding=%d)"


def frame(payload: bytes) -> bytes:
    return struct.pack(">L", len(payload)) + payload


def send_while_receiving(peer: socket.socket, data: bytes) -> threading.Thread:
    """A loopback buffer may hold less than ``data``, so a send that waits
    for the transport to read must not block the test that reads."""
    sender = threading.Thread(target=peer.sendall, args=(data,), daemon=True)
    sender.start()
    return sender


@pytest.fixture
def link():
    """A transport connected to a socket the test speaks for the server."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        transport = FramedTcp("127.0.0.1", listener.getsockname()[1], timeout=5)
        transport.connect()
        peer, _ = listener.accept()
    yield transport, peer
    transport.close()
    peer.close()


@pytest.fixture
def allocations():
    tracemalloc.start()
    yield lambda: tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()


class TestFrames:
    def test_messages_arrive_one_frame_each(self, link):
        transport, peer = link
        peer.sendall(frame(b"first") + frame(b"second"))

        assert transport.recv(5) == b"first"
        assert transport.recv(5) == b"second"

    def test_a_netbios_keepalive_is_skipped(self, link):
        transport, peer = link
        peer.sendall(b"\x85\x00\x00\x00" + frame(b"message"))

        assert transport.recv(5) == b"message"

    def test_a_server_closing_mid_frame_reads_as_closed(self, link):
        transport, peer = link
        peer.sendall(frame(b"x" * 100)[:50])
        peer.close()

        assert transport.recv(5) == b""
        assert not transport.connected


class TestATimeoutMidFrame:
    @pytest.mark.parametrize("cut", [2, 4 + 512 * 1024], ids=["header", "payload"])
    def test_the_next_receive_finishes_the_frame(self, link, cut):
        """The bytes either side of the cut read as a 2 GiB length to a
        transport that lost its place."""
        transport, peer = link
        payload = bytearray(_MiB)
        payload[512 * 1024 : 512 * 1024 + 4] = b"\x85\x00\x00\x00"
        sent = frame(bytes(payload))
        head = send_while_receiving(peer, sent[:cut])

        with pytest.raises(TimeoutError):
            transport.recv(0)
        head.join(5)
        tail = send_while_receiving(peer, sent[cut:] + frame(b"next"))

        assert transport.recv(5) == payload
        assert transport.recv(5) == b"next"
        tail.join(5)


class TestABrokenStream:
    def test_a_header_no_smb2_server_sends_closes_the_connection(
        self, link, allocations
    ):
        transport, peer = link
        peer.sendall(b"\xff\xff\xff\xff")

        with pytest.raises(SMBConnectionClosed, match="ff ff ff ff"):
            transport.recv(5)

        assert not transport.connected
        assert allocations() < _MiB

    def test_a_connection_drops_a_server_that_announces_gigabytes(self, allocations):
        """Through ``smbprotocol``'s own connection, which must be building
        its socket from the guarded transport."""
        with socket.create_server(("127.0.0.1", 0)) as listener:

            def answer_the_negotiation_with_a_huge_frame():
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(5)
                    peer.recv(65536)
                    peer.sendall(b"\xff\xff\xff\xf0")
                    peer.recv(1)

            server = threading.Thread(
                target=answer_the_negotiation_with_a_huge_frame, daemon=True
            )
            server.start()
            connection = Connection(
                uuid.uuid4(), "127.0.0.1", listener.getsockname()[1]
            )
            started = time.monotonic()

            with pytest.raises(SMBConnectionClosed):
                connection.connect(timeout=5)

            server.join(5)
        assert time.monotonic() - started < 3
        assert allocations() < 16 * _MiB


def _silence(silent_s: float = 30.4) -> ServerSilent:
    return ServerSilent("recv idle for 15.0s (0/4 bytes)", "127.0.0.1", 1445, silent_s)


def _worker_died(error, *, cause=None, context=None) -> logging.LogRecord:
    """The record ``smbprotocol``'s receive worker logs as ``error`` ends it."""
    error.__cause__ = cause
    error.__context__ = context
    return logging.LogRecord(
        "smbprotocol.connection",
        logging.ERROR,
        __file__,
        0,
        _WORKER_DIED,
        (3,),
        (type(error), error, None),
    )


class TestASilentServer:
    """A server that says nothing for long enough loses its connection, and
    ``smbprotocol`` reports that as an error with a traceback. It is a NAS
    asleep or switched off, and the next request connects again, so one
    warning of the plugin's own says it instead."""

    def test_a_receive_that_hears_nothing_says_from_where_and_for_how_long(
        self, link
    ):
        transport, peer = link
        peer.sendall(frame(b"first"))
        assert transport.recv(5) == b"first"

        with pytest.raises(ServerSilent) as silent:
            transport.recv(0)

        assert 1 <= silent.value.silent_s < 3
        assert silent.value.location == f"smb://127.0.0.1:{transport.port}"

    def test_the_location_reads_as_a_share_s_starts(self):
        assert ServerSilent("", "nas", 445, 0).location == "smb://nas"
        assert ServerSilent("", "fe80::1", 1445, 0).location == "smb://[fe80::1]:1445"

    @pytest.mark.parametrize(
        "record",
        [
            _worker_died(
                SMBConnectionClosed("Connection timed out."), cause=_silence()
            ),
            _worker_died(_silence()),
        ],
        ids=["caused by the silence", "the silence itself"],
    )
    def test_the_worker_ending_on_the_silence_is_one_warning(self, caplog, record):
        assert not SilentServerReport().filter(record)

        [warning] = caplog.records
        assert (warning.name, warning.levelno) == ("smb_transport", logging.WARNING)
        assert warning.getMessage().startswith(
            "smb://127.0.0.1:1445 sent nothing for 30 s"
        )
        assert warning.exc_info is None

    @pytest.mark.parametrize(
        "record",
        [
            _worker_died(SMBConnectionClosed("The server sent ff ff ff ff")),
            _worker_died(
                SMBConnectionClosed("Connection closed"),
                cause=ConnectionResetError(104, "Connection reset by peer"),
            ),
            _worker_died(BrokenPipeError(32, "Broken pipe"), context=_silence()),
            _worker_died(KeyError(7)),
        ],
        ids=["another cause", "a reset", "the echo not sent", "a bug"],
    )
    def test_any_other_end_of_the_worker_stays_its_error(self, caplog, record):
        assert SilentServerReport().filter(record)
        assert not caplog.records

    def test_smbprotocol_s_own_worker_ending_on_the_silence_logs_only_the_warning(
        self, caplog, monkeypatch
    ):
        """Through ``smbprotocol``'s real receive worker, its echo unanswered:
        a change to how it reports the end, or to what it ends on, shows
        here rather than as tracebacks in a user's log."""
        monkeypatch.setenv("SMB_EXPERIMENTAL_TRANSPORT_RECEIVE_TIMEOUT", "1")
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            connection = Connection(uuid.uuid4(), "127.0.0.1", port)
            connection.transport = FramedTcp("127.0.0.1", port, timeout=5)
            connection.transport.connect()
            peer, _ = listener.accept()
        echo = SMB2HeaderRequest()
        echo["command"] = Commands.SMB2_ECHO
        echo["reserved"] = 1
        connection.outstanding_requests[1] = Request(echo, SMB2Echo, connection)

        with peer:
            connection._process_message_thread()

        assert isinstance(connection._t_exc, SMBConnectionClosed)
        assert not connection.transport.connected
        reported = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert [(r.name, r.levelno) for r in reported] == [
            ("smb_transport", logging.WARNING)
        ]
        assert reported[0].getMessage().startswith(
            f"smb://127.0.0.1:{port} sent nothing for 1 s"
        )
