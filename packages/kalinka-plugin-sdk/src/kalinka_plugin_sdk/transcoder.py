"""SDK 3.30: decoding and converting audio through the server's transcoder.

The transcoder is a process beside the server that reads a track, from a file,
over HTTP or off an SMB share, and serves it converted as an HTTP stream. A
plugin that needs samples rather than files, to analyse music for one, asks it
instead of carrying decoders of its own::

    async with contextlib.aclosing(
        await context.transcoder.open(
            TranscodeSource("file:///music/a.dsf", "audio/dsd", length_ms=10_000),
            TranscodeOutput(WAV, sample_rate_hz=48_000, channels=1),
        )
    ) as audio:
        ...  # GET audio.url

It is optional: a server may run without one, so have an answer for
:class:`TranscoderUnavailable`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional, Protocol

FLAC = "audio/flac"
WAV = "audio/wav"
#: Vorbis, lossy.
OGG = "audio/ogg"


class TranscoderUnavailable(Exception):
    """No transcoder is there to take the request, or it did not answer."""


class TranscodeRefused(Exception):
    """The transcoder did not open the track.

    ``reason`` is "unsupported", for a source or a conversion it can never do,
    "unreadable", or "busy" while it runs as many streams as it may.
    """

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


@dataclass(frozen=True)
class SmbAccount:
    """Who a share is read as."""

    username: str
    password: str = field(repr=False)
    domain: str = ""


@dataclass(frozen=True)
class TranscodeSource:
    """A track, or a stretch of one: an http, https, file or smb URI.

    A file or smb path is taken as it is, never percent-decoded. The URI may
    carry a signed query, so it stays out of the repr.
    """

    uri: str = field(repr=False)
    mime_type: str
    start_offset_ms: int = 0
    #: How much to take from there on; None for the rest. Less comes when the
    #: track ends first.
    length_ms: Optional[int] = None
    #: ``(first frame, frame past the last, sample rate)`` of a track that is
    #: one stretch of a longer FLAC or WAV file. The offset counts from it.
    frame_range: Optional[tuple[int, int, int]] = None
    #: Who an smb share is read as; None for a guest.
    account: Optional[SmbAccount] = None
    #: Near the offset will do, where that spares reading the whole source to
    #: find the exact place: in an MP3.
    approximate_start: bool = False


@dataclass(frozen=True)
class DsdToPcm:
    """How a DSD source becomes PCM, in the values of the renderer's settings."""

    #: Of the DSD family's base rate, 44.1 or 48 kHz. Automatic takes the
    #: output's own rate when that is one of these, else 4x.
    pcm_rate: Literal["auto", "1x", "2x", "4x", "8x"] = "auto"
    filter: Literal["auto", "30k", "50k", "wide"] = "auto"
    #: "safe" raises it by 2.8 dB, the others by as many dB as they say.
    gain: Literal["safe", "0", "6"] = "safe"


@dataclass(frozen=True)
class TranscodeOutput:
    """What to turn it into; None leaves a property as the source has it.

    Asked for with every track: the transcoder has no settings of its own.
    """

    media_type: str = FLAC
    sample_rate_hz: Optional[int] = None
    #: 1 mixes down; 2 plays mono on both.
    channels: Optional[int] = None
    #: 16 or 24, and 32 for WAV.
    bits_per_sample: Optional[int] = None
    dsd: DsdToPcm = DsdToPcm()
    #: Upper limit, used when sample_rate_hz is None.
    max_sample_rate_hz: Optional[int] = None
    #: The rates it may have, empty for any. One not here becomes the closest.
    sample_rates_hz: tuple[int, ...] = ()


class TranscodedAudio(Protocol):
    """An open track, buffered and ready to be read."""

    @property
    def url(self) -> str:
        """Where to GET it, from the server's machine. The body has no
        length and no ranges; one cut short ends without its last chunk. Each
        GET gives the whole of it, from the start."""
        ...

    @property
    def media_type(self) -> str: ...

    @property
    def duration_ms(self) -> Optional[int]:
        """None when the source does not say exactly."""
        ...

    async def aclose(self) -> None:
        """Let go of it and cut off whoever reads it. Safe to repeat."""
        ...


class Transcoder(Protocol):
    """Opens tracks, any number of them side by side."""

    @property
    def available(self) -> bool:
        """Whether a transcoder is connected now. It may come and go while the
        server runs."""
        ...

    async def open(
        self, source: TranscodeSource, output: TranscodeOutput = TranscodeOutput()
    ) -> TranscodedAudio:
        """Open a track, to be read until it is closed.

        Read it at once: one that nobody has begun to read within 30 seconds
        is closed. It holds one of the transcoder's few places, so close it as
        soon as it is done with.

        @raise TranscodeRefused when it cannot be read or converted.
        @raise TranscoderUnavailable when there is no transcoder to ask.
        """
        ...
