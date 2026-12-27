"""The Core's connection to the transcoder.

The transcoder is a process on this machine that listens on a Unix socket. Told
of a track, it opens it and serves it, converted, over HTTP on a port of its own
(``transcoder.proto``). A server without one is none the worse: it is looked for
quietly, and what needs it asks whether it is there.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from google.protobuf.message import DecodeError
from kalinka_plugin_sdk import paths
from kalinka_plugin_sdk.transcoder import (
    TranscodeOutput,
    TranscodeRefused,
    TranscoderUnavailable,
    TranscodeSource,
)
from websockets.asyncio.client import ClientConnection, unix_connect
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

_CONTROL_BYTES = 64 * 1024
_SLOT_RETRY_S = 0.25
CONNECT_TIMEOUT_S = 5.0
#: Between looks for a transcoder that is not there, or no longer.
SEARCH_INTERVAL_S = 5.0
#: To take a track in, before anything is read. Commands to a renderer wait.
ACCEPT_TIMEOUT_S = 3.0
#: A source on the network may take a while to open.
OPEN_TIMEOUT_S = 20.0

_STOPPED = "The transcoder stopped"


@dataclass(eq=False)
class TranscodedStream:
    """An open track, buffered and ready to be read; the SDK's TranscodedAudio."""

    stream_id: str = field(repr=False)
    #: As read on this machine. Whoever has it can read the track.
    url: str = field(repr=False)
    media_type: str
    #: What the source decodes to, and what comes out of the stream.
    source_format: Optional[AudioFormatInfo]
    output_format: Optional[AudioFormatInfo]
    #: None when the source does not say exactly.
    duration_ms: Optional[int]
    #: The latest another stream of the track can start; None when the source
    #: cannot be sought.
    last_start_offset_ms: Optional[int]
    #: What the transcoder does to the samples in between.
    signal_path: Optional[SignalPath]
    link: "_Link" = field(repr=False)
    #: Why it broke off as it was read, once it has.
    failure: Optional[str] = None
    seek_history_frames: int = 0
    boundaries: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(2), repr=False)

    def fail(self, reason: str) -> None:
        self.failure = reason
        if not self.boundaries.full():
            self.boundaries.put_nowait(None)

    async def offer(
        self,
        after: int,
        revision: int,
        occurrence: int = 0,
        source: Optional[TranscodeSource] = None,
    ) -> None:
        message = pb.Envelope()
        offer = message.successor
        offer.stream_id = self.stream_id
        offer.after = after
        offer.revision = revision
        offer.occurrence = occurrence
        if source is not None:
            describe_source(source, offer.source)
        await self.link.send(message)

    async def hold(self, paused: bool) -> None:
        await self.link.send(pb.Envelope(hold=pb.Hold(stream_id=self.stream_id, paused=paused)))

    async def aclose(self) -> None:
        """End it and cut off whoever reads it. Safe to repeat."""
        await self.link.close_stream(self.stream_id)


class OpeningStream:
    """A track the transcoder has taken in. It can be read from now on: a reader
    that comes before the source is open waits for it."""

    def __init__(
        self, stream_id: str, port: int, path: str, link: "_Link", timeout_s: float
    ):
        self.port = port
        self.path = path
        self._stream_id = stream_id
        self._link = link
        self._timeout_s = timeout_s

    async def opened(self) -> TranscodedStream:
        """The stream, once its source is open. Raises as
        :meth:`TranscoderClient.open` does; then, or cancelled, it is closed."""
        try:
            opened = (await self._link.answer(self._stream_id, self._timeout_s)).opened
        except BaseException:
            await self.aclose()
            raise
        stream = TranscodedStream(
            stream_id=self._stream_id,
            url=f"http://127.0.0.1:{self.port}{self.path}",
            media_type=opened.media_type,
            source_format=to_audio_format(audio_format_to_dict(opened.source_format)),
            output_format=to_audio_format(audio_format_to_dict(opened.output_format)),
            duration_ms=opened.duration_ms if opened.HasField("duration_ms") else None,
            last_start_offset_ms=(
                opened.last_start_offset_ms
                if opened.HasField("last_start_offset_ms")
                else None
            ),
            seek_history_frames=opened.seek_history_frames,
            signal_path=to_signal_path(signal_path_to_dict(opened.signal_path)),
            link=self._link,
        )
        self._link.opened(stream)
        return stream

    async def aclose(self) -> None:
        await self._link.close_stream(self._stream_id)


class TranscoderClient:
    """Opens tracks on the transcoder, any number of them at once; the SDK's
    Transcoder."""

    def __init__(
        self,
        socket_path: Optional[Path] = None,
        accept_timeout_s: float = ACCEPT_TIMEOUT_S,
        open_timeout_s: float = OPEN_TIMEOUT_S,
        search_interval_s: float = SEARCH_INTERVAL_S,
    ):
        self._path = socket_path or default_socket_path()
        self._accept_timeout_s = accept_timeout_s
        self._open_timeout_s = open_timeout_s
        self._search_interval_s = search_interval_s
        self._link: Optional[_Link] = None
        self._audio_port: Optional[int] = None
        self._connecting = asyncio.Lock()
        self._search: Optional[asyncio.Task] = None
        self._observers: list[Callable[[], None]] = []

    def start(self) -> None:
        """Look for the transcoder, and again whenever it is lost."""
        self._search = asyncio.create_task(self._keep_connected())

    @property
    def available(self) -> bool:
        return self._link is not None and not self._link.lost

    @property
    def audio_port(self) -> Optional[int]:
        """Where the streams are, or were last; None before it was ever found."""
        return self._audio_port

    def on_available_changed(self, callback: Callable[[], None]) -> None:
        self._observers.append(callback)

    async def open(
        self, source: TranscodeSource, output: TranscodeOutput = TranscodeOutput()
    ) -> TranscodedStream:
        """Open a track, to be read until it is closed.

        Raises :class:`TranscodeRefused` when it cannot be read or converted,
        and :class:`TranscoderUnavailable`.
        """
        return await (await self.begin(source, output)).opened()

    async def begin(
        self,
        source: TranscodeSource,
        output: Optional[TranscodeOutput] = TranscodeOutput(),
        *,
        playback: Optional[pb.Playback] = None,
    ) -> OpeningStream:
        """Return the reader path on acceptance. None requests original SMB bytes."""
        link = await self._connected()
        stream_id = secrets.token_urlsafe(24)
        try:
            message = _open_message(stream_id, source, output)
            if playback is not None:
                message.open.playback.CopyFrom(playback)
            loop = asyncio.get_running_loop()
            priority = playback is not None or output is None
            deadline = loop.time() + _SLOT_RETRY_S
            while True:
                await link.send(message)
                try:
                    reply = await link.answer(stream_id, self._accept_timeout_s)
                    break
                except TranscodeRefused as error:
                    # A cancelled graph can still be returning its decoder slot.
                    if error.reason != "busy" or not priority or loop.time() >= deadline:
                        raise
                    await asyncio.sleep(0.01)
        except BaseException:
            await link.close_stream(stream_id)
            raise
        return OpeningStream(
            stream_id, link.audio_port, reply.accepted.path, link, self._open_timeout_s
        )

    async def shutdown(self) -> None:
        """Hang up, which ends every stream."""
        search, self._search = self._search, None
        if search is not None:
            search.cancel()
            await asyncio.gather(search, return_exceptions=True)
        link, self._link = self._link, None
        if link is not None:
            await link.hang_up()

    async def _connected(self) -> "_Link":
        async with self._connecting:
            if self._link is None or self._link.lost:
                self._link = await self._connect()
                self._audio_port = self._link.audio_port
                logger.info("Connected to the transcoder at %s", self._path)
                self._tell()
            return self._link

    async def _connect(self) -> "_Link":
        unavailable = TranscoderUnavailable(f"no transcoder answers at {self._path}")
        try:
            socket = await unix_connect(
                str(self._path),
                "ws://localhost/v1",
                open_timeout=CONNECT_TIMEOUT_S,
                compression=None,
                logger=_socket_logger,
            )
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise unavailable from exc
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                ready = _parsed(await socket.recv())
            if ready.WhichOneof("payload") != "ready":
                raise DecodeError("not a greeting")
        except (TimeoutError, ConnectionClosed, DecodeError) as exc:
            await socket.close()
            raise unavailable from exc
        except BaseException:
            await socket.close()
            raise
        if ready.ready.protocol != 2:
            await socket.close()
            logger.warning("Incompatible transcoder. Install the matching server bundle")
            raise TranscoderUnavailable("Unsupported transcoder protocol")
        return _Link(socket, ready.ready.audio_port, self._lost)

    async def _keep_connected(self) -> None:
        while True:
            try:
                await (await self._connected()).ended()
            except TranscoderUnavailable as exc:
                logger.debug("%s", exc)
            await asyncio.sleep(self._search_interval_s)

    def _lost(self) -> None:
        logger.info("Lost the transcoder at %s", self._path)
        self._tell()

    def _tell(self) -> None:
        for observer in self._observers:
            observer()


class _Link:
    """One connection, and the answers that came on it. Every stream opened on
    it ends with it."""

    def __init__(
        self, socket: ClientConnection, audio_port: int, on_lost: Callable[[], None]
    ):
        self.audio_port = audio_port
        self._socket = socket
        # What was answered about each stream still opening; None once lost.
        self._answers: dict[str, asyncio.Queue[Optional[pb.Envelope]]] = {}
        self._streams: dict[str, TranscodedStream] = {}
        self._listening = asyncio.create_task(self._listen())
        self._listening.add_done_callback(lambda _: on_lost())

    @property
    def lost(self) -> bool:
        return self._listening.done()

    async def ended(self) -> None:
        await asyncio.wait([self._listening])

    def opened(self, stream: TranscodedStream) -> None:
        self._answers.pop(stream.stream_id, None)
        if self.lost:
            stream.fail(_STOPPED)
            return
        self._streams[stream.stream_id] = stream

    async def send(self, message: pb.Envelope) -> None:
        """Ask for a stream, whose answers are kept from now on."""
        if message.ByteSize() > _CONTROL_BYTES:
            raise TranscodeRefused("unsupported", "The source description is too large")
        if message.HasField("open"):
            self._answers[message.open.stream_id] = asyncio.Queue()
        try:
            await self._socket.send(message.SerializeToString())
        except ConnectionClosed as exc:
            raise TranscoderUnavailable("the transcoder is gone") from exc

    async def answer(self, stream_id: str, timeout_s: float) -> pb.Envelope:
        """The next answer about a stream; a refusal is raised."""
        answers = self._answers.get(stream_id)
        if answers is None or (self.lost and answers.empty()):
            raise TranscoderUnavailable("the transcoder is gone")
        try:
            async with asyncio.timeout(timeout_s):
                reply = await answers.get()
        except TimeoutError as exc:
            raise TranscoderUnavailable("the transcoder did not answer") from exc
        if reply is None:
            raise TranscoderUnavailable("the transcoder is gone")
        if reply.WhichOneof("payload") == "refused":
            refused = reply.refused
            reason = pb.Refused.Reason.Name(refused.reason).removeprefix("REASON_")
            raise TranscodeRefused(reason.lower(), refused.detail)
        return reply

    async def close_stream(self, stream_id: str) -> None:
        if stream_id not in self._answers and stream_id not in self._streams:
            return
        self._answers.pop(stream_id, None)
        self._streams.pop(stream_id, None)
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
                self._hear(_parsed(data))
        except ConnectionClosed:
            pass
        except DecodeError:
            logger.warning("The transcoder sent what is no message; hanging up")
            await self._socket.close()
        finally:
            for answers in self._answers.values():
                answers.put_nowait(None)
            for stream in self._streams.values():
                stream.fail(_STOPPED)
            self._streams.clear()

    def _hear(self, message: pb.Envelope) -> None:
        kind = message.WhichOneof("payload")
        if kind in ("accepted", "opened", "refused"):
            answers = self._answers.get(getattr(message, kind).stream_id)
            if answers is not None:
                answers.put_nowait(message)
        elif kind == "boundary":
            stream = self._streams.get(message.boundary.stream_id)
            if stream is not None and not stream.boundaries.full():
                stream.boundaries.put_nowait(message.boundary)
        elif kind == "failed":
            logger.warning("A transcoded stream broke off: %s", message.failed.detail)
            stream = self._streams.get(message.failed.stream_id)
            if stream is not None:
                stream.fail(message.failed.detail)


def default_socket_path() -> Path:
    return Path(paths.prefix()) / "run/kalinka-transcoder/control.sock"


def _parsed(data: str | bytes) -> pb.Envelope:
    if isinstance(data, str):
        raise DecodeError("text")
    return pb.Envelope.FromString(data)


def _open_message(
    stream_id: str, source: TranscodeSource, output: Optional[TranscodeOutput]
) -> pb.Envelope:
    message = pb.Envelope()
    request = message.open
    request.stream_id = stream_id
    describe_source(source, request.source)
    if output is None:
        request.smb_passthrough = True
        return message
    request.output.media_type = output.media_type
    request.output.sample_rate_hz = output.sample_rate_hz or 0
    request.output.max_sample_rate_hz = output.max_sample_rate_hz or 0
    request.output.sample_rates_hz.extend(output.sample_rates_hz)
    request.output.channels = output.channels or 0
    request.output.bits_per_sample = output.bits_per_sample or 0
    request.output.dsd.pcm_rate = output.dsd.pcm_rate
    request.output.dsd.filter = output.dsd.filter
    request.output.dsd.gain = output.dsd.gain
    return message


def describe_source(source: TranscodeSource, target: pb.Source) -> None:
    target.uri = source.uri
    target.mime_type = source.mime_type
    target.start_offset_ms = source.start_offset_ms
    target.approximate_start = source.approximate_start
    if source.length_ms is not None:
        target.length_ms = source.length_ms
    if source.frame_range is not None:
        start, end, rate = source.frame_range
        target.frame_range.start_frame = start
        target.frame_range.end_frame = end
        target.frame_range.sample_rate_hz = rate
    if source.account is not None:
        target.smb.username = source.account.username
        target.smb.password = source.account.password
        target.smb.domain = source.account.domain
