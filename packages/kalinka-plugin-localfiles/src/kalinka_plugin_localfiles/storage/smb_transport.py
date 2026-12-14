"""The socket under ``smbprotocol``, which no stream can talk into a huge buffer.

``smbprotocol`` sizes a frame from all 32 bits of its header and zero-fills a
buffer that big before the first byte of it arrives. When a receive times out
partway through a frame, what had arrived is dropped, and the next header is
read from the middle of the last payload: four bytes of audio taken for a
length of up to 4 GiB, allocated and filled at once.

A server that falls silent ends its connection too, and that is reported
here as one warning rather than as ``smbprotocol``'s error and traceback.
"""

from __future__ import annotations

import errno
import logging
import select
import time
from typing import Optional

from smbprotocol.exceptions import SMBConnectionClosed
from smbprotocol.transport import Tcp

_HEADER_SIZE = 4
_SESSION_MESSAGE = 0x00
_SESSION_KEEPALIVE = 0x85
_PEER_GONE = (errno.ESHUTDOWN, errno.ECONNRESET, errno.ECONNABORTED)
_SMB_PORT = 445

logger = logging.getLogger(__name__.split(".")[-1])


class ServerSilent(TimeoutError):
    """The server sent nothing for a whole receive timeout.

    ``smbprotocol`` answers the first with an echo, and the next, with the
    echo still unanswered, by closing the connection with this as the cause.

    @param silent_s How long since the server last sent anything.
    """

    def __init__(self, message: str, server: str, port: int, silent_s: float):
        super().__init__(message)
        self.server = server
        self.port = port
        self.silent_s = silent_s

    @property
    def location(self) -> str:
        """The server as a share's location starts, ``smb://host[:port]``."""
        host = f"[{self.server}]" if ":" in self.server else self.server
        authority = host if self.port == _SMB_PORT else f"{host}:{self.port}"
        return f"smb://{authority}"


class SilentServerReport(logging.Filter):
    """Reports a connection closed on a silent server as one warning.

    ``smbprotocol`` logs it with ``log.exception``: an ERROR and a traceback
    for a NAS that is asleep or switched off, which is no fault here, and
    the next request connects again. A record whose exception is not, or was
    not caused by, :class:`ServerSilent` passes as it is.

    @note For ``smbprotocol.connection``, the logger its receive worker uses.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        silence = _silence_behind(record)
        if silence is None:
            return True
        logger.warning(
            "%s sent nothing for %.0f s, so this connection to it is closed; "
            "the next request connects again",
            silence.location,
            silence.silent_s,
        )
        return False


def _silence_behind(record: logging.LogRecord) -> Optional[ServerSilent]:
    error = record.exc_info[1] if record.exc_info else None
    for candidate in (error, getattr(error, "__cause__", None)):
        if isinstance(candidate, ServerSilent):
            return candidate
    return None


class FramedTcp(Tcp):
    """Direct TCP transport that keeps its place in the stream.

    A header is checked before anything is sized from it. Its first byte is
    zero and the length is the other three (MS-SMB2 2.1), so no frame
    claims more than 16 MiB. Anything else means the stream is not SMB2 or
    has lost its place, and the connection is closed rather than read on.

    A receive that times out keeps what has arrived of the frame, and the
    next one carries on from there. ``smbprotocol`` answers the timeout with
    an echo and receives again, so a server that pauses mid-frame is waited
    for exactly as one that pauses between frames.

    @note Receives come from one thread, the connection's worker, as with
        the class this replaces.
    """

    def __init__(self, server, port, timeout=None):
        super().__init__(server, port, timeout)
        self._expect_header()
        self._heard_at = time.monotonic()

    def connect(self) -> None:
        super().connect()
        self._expect_header()
        self._heard_at = time.monotonic()

    def recv(self, timeout: float) -> bytes:
        """The next SMB2 message, or ``b""`` once the socket has closed.

        @throws ServerSilent when the server says nothing for ``timeout``
            seconds; the frame in progress is kept for the next call.
        @throws SMBConnectionClosed when a header is not one an SMB2 server
            sends; the connection is closed by then.
        """
        while True:
            filled, timeout = self._fill(timeout)
            if not filled:
                return b""
            if self._in_payload:
                message = bytes(self._frame)
                self._expect_header()
                return message
            length = self._payload_length()
            if length:
                self._frame = bytearray(length)
                self._filled = 0
                self._in_payload = True
            else:
                self._expect_header()

    def _expect_header(self) -> None:
        self._frame = bytearray(_HEADER_SIZE)
        self._filled = 0
        self._in_payload = False

    def _payload_length(self) -> int:
        """The length a header announces. A NetBIOS keepalive (RFC 1002
        4.3.7) announces nothing and is skipped like an empty message."""
        kind = self._frame[0]
        length = int.from_bytes(self._frame[1:], "big")
        if kind == _SESSION_MESSAGE or (kind == _SESSION_KEEPALIVE and not length):
            return length
        self.close()
        raise SMBConnectionClosed(
            f"The server sent {self._frame.hex(' ')} where an SMB2 frame "
            f"header belongs; the connection is closed"
        )

    def _fill(self, timeout: float) -> tuple[bool, float]:
        """Receive until the frame buffer is full.

        @return Whether it filled, False once the socket has closed, and
            what remains of ``timeout``.
        """
        view = memoryview(self._frame)
        while self._filled < len(self._frame):
            start = time.monotonic()
            with self._close_lock:
                if not self.connected:
                    return False, timeout
                ready = select.select([self._sock], [], [], max(timeout, 1))[0]
                now = time.monotonic()
                idle = now - start
                timeout -= idle
                if not ready:
                    raise ServerSilent(
                        f"recv idle for {idle:.1f}s "
                        f"({self._filled}/{len(self._frame)} bytes)",
                        self.server,
                        self.port,
                        now - self._heard_at,
                    )
                try:
                    received = self._sock.recv_into(view[self._filled :])
                except OSError as e:
                    if e.errno not in _PEER_GONE:
                        raise
                    logger.warning(
                        "SMB socket aborted by peer (%s), treating as closed",
                        errno.errorcode.get(e.errno, e.errno),
                    )
                    received = 0
            if not received:
                self.close()
                return False, timeout
            self._heard_at = now
            self._filled += received
        return True, timeout
