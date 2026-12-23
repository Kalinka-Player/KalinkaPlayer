"""The Core's connection to the transcoder.

The transcoder is a process on this machine that listens on a fixed port. Told
of a track, it opens it and serves it, converted, as an HTTP stream of its own
(``transcoder.proto``). It is connected to when a stream is first wanted, so a
server without one is none the worse.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from typing import Callable, Optional

from google.protobuf.message import DecodeError
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .renderer_state import audio_format_to_dict, signal_path_to_dict
from .stream_state import (
    AudioFormatInfo,
    SignalPath,
    to_audio_format,
    to_signal_path,
)
from .transcoder_proto import transcoder_pb2 as pb

logger = logging.getLogger(__name__.split(".")[-1])

# At debug level the library logs what it sends, passwords of shares included.
_socket_logger = logging.getLogger(f"{logger.name}.socket")
_socket_logger.setLevel(logging.INFO)

DEFAULT_ADDRESS = "127.0.0.1:8010"
CONNECT_TIMEOUT_S = 5.0
#: A source on the network may take a while to open.
OPEN_TIMEOUT_S = 20.0


class TranscoderUnavailable(Exception):
    """No transcoder is there to take the request, or it did not answer."""


class TranscodeRefused(Exception):
    """The transcoder did not open the track.

    ``reason`` is "unsupported", "unreadable" or "busy".
    """

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


@dataclass(frozen=True)
class SmbAccount:
    username: str
    password: str = field(repr=False)
    domain: str = ""


@dataclass(frozen=True)
class TranscodeSource:
    """A track to read: an http, https, file or smb URI.

    A file or smb path is taken as it is, never percent-decoded. The URI may
    carry a signed query, so it stays out of the repr.
    """

    uri: str = field(repr=False)
    mime_type: str
    start_offset_ms: int = 0
    #: ``(first frame, frame past the last, sample rate)`` of a track that is
    #: one stretch of a longer file.
    frame_range: Optional[tuple[int, int, int]] = None
    #: Who an smb share is read as; None for a guest.
    account: Optional[SmbAccount] = None


@dataclass(frozen=True)
class TranscodeOutput:
    """What to turn it into; None leaves a property as the source has it."""

    media_type: str = "audio/flac"
    sample_rate_hz: Optional[int] = None
    channels: Optional[int] = None
    bits_per_sample: Optional[int] = None


@dataclass(frozen=True)
class TranscodedStream:
    """An open track, buffered and ready to be read."""

    stream_id: str = field(repr=False)
    #: Can be read on this machine only. Whoever has it can read the track.
    url: str = field(repr=False)
    media_type: str
    #: What the source decodes to, and what comes out of the stream.
    source_format: Optional[AudioFormatInfo]
    output_format: Optional[AudioFormatInfo]
    #: None when the source does not say exactly.
    duration_ms: Optional[int]
    #: What the transcoder does to the samples in between.
    signal_path: Optional[SignalPath]
    link: "_Link" = field(repr=False, compare=False)


class TranscoderClient:
    """Opens tracks on the transcoder, any number of them at once."""

    def __init__(
        self,
        address: str = DEFAULT_ADDRESS,
        open_timeout_s: float = OPEN_TIMEOUT_S,
        on_failed: Optional[Callable[[str, str], None]] = None,
    ):
        """``on_failed`` is told the stream id, and why, when a stream breaks
        off as it is read."""
        self._address = address
        self._open_timeout_s = open_timeout_s
        self._on_failed = on_failed
        self._link: Optional[_Link] = None
        self._connecting = asyncio.Lock()

    async def open(
        self, source: TranscodeSource, output: TranscodeOutput = TranscodeOutput()
    ) -> TranscodedStream:
        """Open a track, to be read until :meth:`close`.

        Raises :class:`TranscodeRefused` when it cannot be read or converted,
        and :class:`TranscoderUnavailable`.
        """
        link = await self._connected()
        stream_id = secrets.token_urlsafe(24)
        try:
            reply = await asyncio.wait_for(
                link.ask(stream_id, _open_message(stream_id, source, output)),
                self._open_timeout_s,
            )
        except asyncio.CancelledError:
            await link.close_stream(stream_id)
            raise
        except TimeoutError as exc:
            await link.close_stream(stream_id)
            raise TranscoderUnavailable("the transcoder did not answer") from exc
        except ConnectionClosed as exc:
            raise TranscoderUnavailable("the transcoder is gone") from exc
        if reply.WhichOneof("payload") == "refused":
            refused = reply.refused
            reason = pb.Refused.Reason.Name(refused.reason).removeprefix("REASON_")
            raise TranscodeRefused(reason.lower(), refused.detail)
        opened = reply.opened
        return TranscodedStream(
            stream_id=stream_id,
            url=f"http://{self._address}{opened.path}",
            media_type=opened.media_type,
            source_format=to_audio_format(audio_format_to_dict(opened.source_format)),
            output_format=to_audio_format(audio_format_to_dict(opened.output_format)),
            duration_ms=opened.duration_ms if opened.HasField("duration_ms") else None,
            signal_path=to_signal_path(signal_path_to_dict(opened.signal_path)),
            link=link,
        )

    async def close(self, stream: TranscodedStream) -> None:
        """End a stream and cut off whoever reads it. Safe to repeat."""
        await stream.link.close_stream(stream.stream_id)

    async def shutdown(self) -> None:
        """Hang up, which ends every stream."""
        link, self._link = self._link, None
        if link is not None:
            await link.hang_up()

    async def _connected(self) -> "_Link":
        async with self._connecting:
            if self._link is None or self._link.lost:
                try:
                    socket = await connect(
                        f"ws://{self._address}/v1",
                        open_timeout=CONNECT_TIMEOUT_S,
                        compression=None,
                        proxy=None,
                        logger=_socket_logger,
                    )
                except (OSError, TimeoutError, WebSocketException) as exc:
                    raise TranscoderUnavailable(
                        f"no transcoder answers at {self._address}"
                    ) from exc
                logger.info("Connected to the transcoder at %s", self._address)
                self._link = _Link(socket, self._failed)
            return self._link

    def _failed(self, stream_id: str, detail: str) -> None:
        logger.warning("A transcoded stream broke off: %s", detail)
        if self._on_failed is not None:
            self._on_failed(stream_id, detail)


class _Link:
    """One connection, and who waits for an answer on it. Every stream opened
    on it ends with it."""

    def __init__(self, socket: ClientConnection, on_failed: Callable[[str, str], None]):
        self._socket = socket
        self._on_failed = on_failed
        self._waiting: dict[str, asyncio.Future[pb.Envelope]] = {}
        self._listening = asyncio.create_task(self._listen())

    @property
    def lost(self) -> bool:
        return self._listening.done()

    async def ask(self, stream_id: str, message: pb.Envelope) -> pb.Envelope:
        """Send ``message`` and wait for what is answered about its stream."""
        answer = asyncio.get_running_loop().create_future()
        self._waiting[stream_id] = answer
        try:
            await self._socket.send(message.SerializeToString())
            return await answer
        finally:
            del self._waiting[stream_id]

    async def close_stream(self, stream_id: str) -> None:
        message = pb.Envelope()
        message.close.stream_id = stream_id
        try:
            await self._socket.send(message.SerializeToString())
        except ConnectionClosed:
            pass  # the stream went with the connection

    async def hang_up(self) -> None:
        await self._socket.close()
        await self._listening

    async def _listen(self) -> None:
        try:
            async for data in self._socket:
                self._hear(data)
        except ConnectionClosed:
            pass
        except DecodeError:
            logger.warning("The transcoder sent what is no message; hanging up")
            await self._socket.close()
        finally:
            for answer in self._waiting.values():
                if not answer.done():
                    answer.set_exception(ConnectionClosed(None, None))

    def _hear(self, data: str | bytes) -> None:
        if isinstance(data, str):
            raise DecodeError("text")
        message = pb.Envelope.FromString(data)
        kind = message.WhichOneof("payload")
        if kind in ("opened", "refused"):
            answer = self._waiting.get(getattr(message, kind).stream_id)
            if answer is not None and not answer.done():
                answer.set_result(message)
        elif kind == "failed":
            self._on_failed(message.failed.stream_id, message.failed.detail)


def _open_message(
    stream_id: str, source: TranscodeSource, output: TranscodeOutput
) -> pb.Envelope:
    message = pb.Envelope()
    request = message.open
    request.stream_id = stream_id
    request.source.uri = source.uri
    request.source.mime_type = source.mime_type
    request.source.start_offset_ms = source.start_offset_ms
    if source.frame_range is not None:
        start, end, rate = source.frame_range
        request.source.frame_range.start_frame = start
        request.source.frame_range.end_frame = end
        request.source.frame_range.sample_rate_hz = rate
    if source.account is not None:
        request.source.smb.username = source.account.username
        request.source.smb.password = source.account.password
        request.source.smb.domain = source.account.domain
    request.output.media_type = output.media_type
    request.output.sample_rate_hz = output.sample_rate_hz or 0
    request.output.channels = output.channels or 0
    request.output.bits_per_sample = output.bits_per_sample or 0
    return message
