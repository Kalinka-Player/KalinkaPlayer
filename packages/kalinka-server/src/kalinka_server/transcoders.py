"""The transcoders registered with this Core, and the transcodes open on them.

A transcoder is a process on this machine that reads a track, converts it and
serves the result over HTTP. It registers itself (see
:mod:`transcoder_ws_handler`); whoever needs a track converted asks here for a
URL to read it from.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from typing import Optional, Sequence

from starlette.websockets import WebSocketDisconnect

from .envelope_link import EnvelopeLink
from .netutils import server_base_url
from .renderer_proto import renderer_pb2 as pb
from .renderer_registry import RendererUnavailable
from .renderer_replies import PendingReplies

logger = logging.getLogger(__name__.split(".")[-1])

DEFAULT_TIMEOUT_S = 5.0


class TranscoderUnavailable(Exception):
    """No transcoder is there to take the request, or it did not answer."""


class TranscodeRefused(Exception):
    """The transcoder cannot do what was asked."""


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
class OpenTranscode:
    transcode_id: str
    #: Anyone who has it can read the track, so it is a secret of its own.
    url: str = field(repr=False)
    link: "TranscoderLink" = field(repr=False)


class TranscoderLink(EnvelopeLink):
    """Send side of one transcoder connection."""

    async def send_open(
        self,
        message_id: int,
        transcode_id: str,
        source: TranscodeSource,
        output: TranscodeOutput,
    ) -> None:
        env = self._envelope(message_id)
        request = env.transcode_open
        request.transcode_id = transcode_id
        request.source.uri = source.uri
        request.source.mime_type = source.mime_type
        request.source.start_offset_ms = source.start_offset_ms
        if source.frame_range is not None:
            start, end, rate = source.frame_range
            request.source.frame_range.start_frame = start
            request.source.frame_range.end_frame = end
            request.source.frame_range.sample_rate_hz = rate
        if source.account is not None:
            request.smb.username = source.account.username
            request.smb.password = source.account.password
            request.smb.domain = source.account.domain
        request.output.media_type = output.media_type
        request.output.sample_rate_hz = output.sample_rate_hz or 0
        request.output.channels = output.channels or 0
        request.output.bits_per_sample = output.bits_per_sample or 0
        await self._send(env)

    async def send_close(self, transcode_id: str) -> None:
        env = self._envelope()
        env.transcode_close.transcode_id = transcode_id
        await self._send(env)


@dataclass(frozen=True)
class TranscoderRecord:
    transcoder_id: str
    name: str
    software_version: str
    stream_port: int
    uri_schemes: Sequence[str]
    output_media_types: Sequence[str]
    link: TranscoderLink = field(repr=False)


class TranscoderRegistry:
    """Holds the connected transcoders and opens transcodes on them."""

    def __init__(self, timeout_s: float = DEFAULT_TIMEOUT_S):
        self._records: dict[str, TranscoderRecord] = {}
        self._pending = PendingReplies("transcode", timeout_s)

    @property
    def records(self) -> tuple[TranscoderRecord, ...]:
        return tuple(self._records.values())

    async def register(self, record: TranscoderRecord) -> None:
        """Take a transcoder in, in place of an older connection of its own."""
        previous = self._records.pop(record.transcoder_id, None)
        self._records[record.transcoder_id] = record
        logger.info(
            "Transcoder '%s' %s registered, streaming on port %d",
            record.name,
            record.software_version,
            record.stream_port,
        )
        if previous is not None:
            await previous.link.replace()

    def disconnect(self, transcoder_id: str, link: TranscoderLink) -> None:
        """Forget a connection; every transcode opened on it is gone with it."""
        record = self._records.get(transcoder_id)
        if record is not None and record.link is link:
            del self._records[transcoder_id]
            logger.info("Transcoder '%s' disconnected", record.name)
        self._pending.handle_disconnect(transcoder_id, link)

    def handle_open_result(
        self,
        transcoder_id: str,
        link: TranscoderLink,
        in_reply_to: int,
        result: pb.TranscodeOpenResult,
    ) -> None:
        self._pending.handle_reply(transcoder_id, link, in_reply_to, result)

    async def open(
        self, source: TranscodeSource, output: TranscodeOutput
    ) -> OpenTranscode:
        """Open a transcode, to be read until :meth:`close`.

        Its URL can be read on this machine only.

        Raises :class:`TranscoderUnavailable` or :class:`TranscodeRefused`. A
        source that cannot be read is found out only by reading the stream.
        """
        record = self._choose(source, output)
        link = record.link
        transcode_id = secrets.token_urlsafe(24)
        try:
            result = await self._pending.request(
                record.transcoder_id,
                link,
                lambda message_id: link.send_open(
                    message_id, transcode_id, source, output
                ),
            )
        except asyncio.CancelledError:
            await self._discard(link, transcode_id)
            raise
        # Starlette raises the last two for a socket closed under the request.
        except (
            RendererUnavailable,
            TimeoutError,
            RuntimeError,
            WebSocketDisconnect,
        ) as exc:
            await self._discard(link, transcode_id)
            raise TranscoderUnavailable(
                f"transcoder '{record.name}' did not answer"
            ) from exc
        if not result.accepted:
            raise TranscodeRefused(result.detail)
        base = server_base_url(("127.0.0.1", record.stream_port))
        return OpenTranscode(transcode_id, base + result.stream_path, link)

    async def close(self, transcode: OpenTranscode) -> None:
        """End a transcode and cut off whoever reads it. Safe to repeat."""
        await self._discard(transcode.link, transcode.transcode_id)

    def _choose(
        self, source: TranscodeSource, output: TranscodeOutput
    ) -> TranscoderRecord:
        if not self._records:
            raise TranscoderUnavailable("no transcoder is connected")
        scheme = source.uri.partition("://")[0]
        for record in self._records.values():
            if (
                scheme in record.uri_schemes
                and output.media_type in record.output_media_types
            ):
                return record
        raise TranscodeRefused("no connected transcoder takes this source and output")

    @staticmethod
    async def _discard(link: TranscoderLink, transcode_id: str) -> None:
        try:
            await link.send_close(transcode_id)
        except Exception:
            pass  # the link is gone, and the transcode with it
