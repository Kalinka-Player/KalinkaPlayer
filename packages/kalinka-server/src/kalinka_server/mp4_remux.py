"""Fragmented MP4 audio re-indexed as one ordinary MP4 file.

A fragmented stream spreads its sample tables over the fragments: each
``moof`` says how its own ``mdat`` divides into samples. An ordinary file
states all of it once, in a ``moov`` ahead of the audio, which is what lets a
player find its place from the first bytes alone. Nothing is decoded and the
samples are not moved within their fragments: the tables are read out of the
``moof`` boxes and written out again as the ``stbl`` of one track.

This module only reads and writes boxes; where the bytes come from is the
caller's business.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from itertools import groupby
from typing import Iterator, Sequence

_AUDIO_HANDLER = b"soun"
#: The sample entries a renderer plays out of MP4: FLAC and AAC.
_SAMPLE_ENTRIES = (b"fLaC", b"mp4a")
_UINT32_MAX = 0xFFFFFFFF
#: More samples than any fragment lists; one that claims more is not read.
_MAX_FRAGMENT_SAMPLES = 1 << 20
_MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)

# tfhd flags
_BASE_DATA_OFFSET = 0x000001
_SAMPLE_DESCRIPTION_INDEX = 0x000002
_DEFAULT_DURATION = 0x000008
_DEFAULT_SIZE = 0x000010
# trun flags
_DATA_OFFSET = 0x000001
_FIRST_SAMPLE_FLAGS = 0x000004
_SAMPLE_DURATION = 0x000100
_SAMPLE_SIZE = 0x000200
_SAMPLE_FLAGS = 0x000400
_SAMPLE_COMPOSITION_OFFSET = 0x000800


class UnsupportedMedia(ValueError):
    """The stream is malformed, or not audio this module re-indexes."""


class Truncated(Exception):
    """The bytes given end before the fragment's tables do.

    @param needed How many bytes from where they began would be enough, as
        far as can be told from what was read.
    """

    def __init__(self, needed: int):
        super().__init__(needed)
        self.needed = needed


@dataclass(frozen=True)
class AudioTrack:
    """What an initialization segment says of the audio track it describes."""

    track_id: int
    timescale: int
    #: The ``stsd`` box whole, copied into the file as it is.
    sample_description: bytes
    default_sample_duration: int = 0
    default_sample_size: int = 0
    #: Where playing starts in the samples, in the timescale: an AAC encoder's
    #: priming, which an edit list has a player skip.
    media_start: int = 0


@dataclass(frozen=True)
class Fragment:
    """One ``moof`` and the samples it describes, within its segment."""

    #: Where the samples begin, from the first byte of the segment.
    payload_offset: int
    sample_sizes: tuple[int, ...]
    sample_durations: tuple[int, ...]
    #: Where the next box begins; None when the fragment's media data runs
    #: to the end of the segment, whatever its length.
    end: int | None

    @property
    def payload_size(self) -> int:
        return sum(self.sample_sizes)


def _boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """Each box in ``data[start:end]`` as its type and the span of its body."""
    at = start
    while at + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, at)
        body = at + 8
        if size == 1:
            if at + 16 > end:
                raise UnsupportedMedia("an MP4 box is cut short")
            (size,) = struct.unpack_from(">Q", data, at + 8)
            body = at + 16
        elif size == 0:
            size = end - at
        if size < body - at or at + size > end:
            raise UnsupportedMedia("an MP4 box runs past its parent")
        yield kind, body, at + size
        at += size


def _child(data: bytes, start: int, end: int, kind: bytes) -> tuple[int, int]:
    for found, body, stop in _boxes(data, start, end):
        if found == kind:
            return body, stop
    raise UnsupportedMedia(f"no {kind.decode('latin-1')} box")


def read_audio_track(init: bytes) -> AudioTrack:
    """The first audio track of an initialization segment.

    @raise UnsupportedMedia If there is none, or its samples are neither FLAC
        nor AAC in the clear.
    """
    try:
        return _audio_track(init)
    except (struct.error, IndexError):
        raise UnsupportedMedia("an MP4 box is cut short") from None


def _audio_track(init: bytes) -> AudioTrack:
    moov = _child(init, 0, len(init), b"moov")
    for kind, body, stop in _boxes(init, *moov):
        if kind != b"trak":
            continue
        mdia = _child(init, body, stop, b"mdia")
        hdlr, _ = _child(init, *mdia, b"hdlr")
        if init[hdlr + 8 : hdlr + 12] != _AUDIO_HANDLER:
            continue
        tkhd, _ = _child(init, body, stop, b"tkhd")
        mdhd, _ = _child(init, *mdia, b"mdhd")
        # Version 1 widens the two times ahead of each of these to 64 bits.
        wide = init[tkhd] == 1
        (track_id,) = struct.unpack_from(">I", init, tkhd + (20 if wide else 12))
        wide = init[mdhd] == 1
        (timescale,) = struct.unpack_from(">I", init, mdhd + (20 if wide else 12))
        minf = _child(init, *mdia, b"minf")
        stbl = _child(init, *minf, b"stbl")
        stsd, stsd_end = _child(init, *stbl, b"stsd")
        (entries,) = struct.unpack_from(">I", init, stsd + 4)
        if entries != 1 or init[stsd + 12 : stsd + 16] not in _SAMPLE_ENTRIES:
            raise UnsupportedMedia("the audio is neither FLAC nor AAC in the clear")
        if not timescale:
            raise UnsupportedMedia("the audio track has no timescale")
        duration, size = _track_defaults(init, moov, track_id)
        return AudioTrack(
            track_id=track_id,
            timescale=timescale,
            sample_description=_box(b"stsd", init[stsd:stsd_end]),
            default_sample_duration=duration,
            default_sample_size=size,
            media_start=_media_start(init, body, stop),
        )
    raise UnsupportedMedia("the stream holds no audio track")


def _media_start(init: bytes, trak: int, trak_end: int) -> int:
    """Where the track's one edit starts playing; zero when it has no edit
    list, or one that does more than skip the start."""
    for kind, body, stop in _boxes(init, trak, trak_end):
        if kind != b"edts":
            continue
        for inner, elst, _ in _boxes(init, body, stop):
            if inner != b"elst":
                continue
            (entries,) = struct.unpack_from(">I", init, elst + 4)
            if entries != 1:
                return 0
            wide = init[elst] == 1
            (start,) = struct.unpack_from(
                ">q" if wide else ">i", init, elst + (16 if wide else 12)
            )
            return max(start, 0)
    return 0


def _track_defaults(
    init: bytes, moov: tuple[int, int], track_id: int
) -> tuple[int, int]:
    for kind, body, stop in _boxes(init, *moov):
        if kind != b"mvex":
            continue
        for inner, trex, _ in _boxes(init, body, stop):
            if inner != b"trex":
                continue
            found, _, duration, size = struct.unpack_from(">4I", init, trex + 4)
            if found == track_id:
                return duration, size
    return 0, 0


def read_fragment(data: bytes, base: int, track: AudioTrack) -> Fragment:
    """The next fragment of a media segment.

    @param data Bytes of the segment that begin on a box boundary.
    @param base Where in the segment ``data`` begins.
    @raise Truncated If ``data`` ends before the fragment's ``moof`` does, or
        before the header of the ``mdat`` after it.
    @raise UnsupportedMedia If the fragment is not laid out as DASH audio is.
    """
    at = 0
    moof = None
    while True:
        if at + 8 > len(data):
            raise Truncated(at + 16)
        size, kind = struct.unpack_from(">I4s", data, at)
        header = 8
        if size == 1:
            if at + 16 > len(data):
                raise Truncated(at + 16)
            (size,) = struct.unpack_from(">Q", data, at + 8)
            header = 16
        # Media data of size zero runs to the end of the segment.
        open_ended = kind == b"mdat" and not size
        if size < header and not open_ended:
            raise UnsupportedMedia("an MP4 box is cut short")
        if kind == b"mdat":
            if moof is None:
                raise UnsupportedMedia("media data comes before its index")
            mdat_end = None if open_ended else at + size
            try:
                return _fragment(data, base, moof, at + header, mdat_end, track)
            except struct.error:
                raise UnsupportedMedia("an MP4 box is cut short") from None
        if kind == b"moof":
            if at + size > len(data):
                raise Truncated(at + size + 16)
            moof = (at, at + header, at + size)
        at += size


def _fragment(
    data: bytes,
    base: int,
    moof: tuple[int, int, int],
    mdat_body: int,
    mdat_end: int | None,
    track: AudioTrack,
) -> Fragment:
    moof_start, body, stop = moof
    sizes: list[int] = []
    durations: list[int] = []
    total = 0
    payload = None
    for kind, traf, traf_end in _boxes(data, body, stop):
        if kind != b"traf":
            continue
        tfhd, _ = _child(data, traf, traf_end, b"tfhd")
        flags, track_id = struct.unpack_from(">II", data, tfhd)
        flags &= 0xFFFFFF
        if track_id != track.track_id:
            continue
        if flags & _BASE_DATA_OFFSET:
            raise UnsupportedMedia("samples are addressed outside their fragment")
        field = tfhd + 8 + (4 if flags & _SAMPLE_DESCRIPTION_INDEX else 0)
        default_duration = track.default_sample_duration
        default_size = track.default_sample_size
        if flags & _DEFAULT_DURATION:
            (default_duration,) = struct.unpack_from(">I", data, field)
            field += 4
        if flags & _DEFAULT_SIZE:
            (default_size,) = struct.unpack_from(">I", data, field)
        for inner, trun, trun_end in _boxes(data, traf, traf_end):
            if inner != b"trun":
                continue
            run_flags, count = struct.unpack_from(">II", data, trun)
            run_flags &= 0xFFFFFF
            field = trun + 8
            if run_flags & _DATA_OFFSET:
                (offset,) = struct.unpack_from(">i", data, field)
                field += 4
                run_start = moof_start + offset
            elif payload is None:
                raise UnsupportedMedia("a fragment does not say where its samples are")
            else:
                run_start = payload + total
            if payload is None:
                payload = run_start
            elif run_start != payload + total:
                raise UnsupportedMedia("a fragment's samples are not contiguous")
            if run_flags & _FIRST_SAMPLE_FLAGS:
                field += 4
            step = sum(
                4
                for flag in (
                    _SAMPLE_DURATION,
                    _SAMPLE_SIZE,
                    _SAMPLE_FLAGS,
                    _SAMPLE_COMPOSITION_OFFSET,
                )
                if run_flags & flag
            )
            if (
                count > _MAX_FRAGMENT_SAMPLES - len(sizes)
                or field + step * count > trun_end
            ):
                raise UnsupportedMedia("a sample run is cut short")
            for index in range(count):
                entry = field + step * index
                duration, size = default_duration, default_size
                if run_flags & _SAMPLE_DURATION:
                    (duration,) = struct.unpack_from(">I", data, entry)
                    entry += 4
                if run_flags & _SAMPLE_SIZE:
                    (size,) = struct.unpack_from(">I", data, entry)
                sizes.append(size)
                durations.append(duration)
                total += size
    if payload is None:
        # No samples of this track here; the fragment is passed over.
        payload = mdat_body
    if payload < mdat_body or (mdat_end is not None and payload + total > mdat_end):
        raise UnsupportedMedia("a fragment's samples lie outside its media data")
    return Fragment(
        payload_offset=base + payload,
        sample_sizes=tuple(sizes),
        sample_durations=tuple(durations),
        end=base + mdat_end if mdat_end is not None else None,
    )


def _box(kind: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _full_box(kind: bytes, version: int, flags: int, *parts: bytes) -> bytes:
    return _box(kind, struct.pack(">I", version << 24 | flags), *parts)


def _runs(values: Sequence[int]) -> list[tuple[int, int]]:
    """Each run of equal values as its length and the value."""
    return [(len(list(run)), value) for value, run in groupby(values)]


def _stbl(track: AudioTrack, fragments: Sequence[Fragment], first_offset: int) -> bytes:
    """The sample table: each fragment's samples as one chunk of the file."""
    durations = _runs([d for f in fragments for d in f.sample_durations])
    sizes = [s for fragment in fragments for s in fragment.sample_sizes]
    offsets = []
    at = first_offset
    for fragment in fragments:
        offsets.append(at)
        at += fragment.payload_size
    large = at > _UINT32_MAX
    chunk_runs = []
    chunk = 1
    for run, samples in _runs([len(f.sample_sizes) for f in fragments]):
        chunk_runs.append(struct.pack(">3I", chunk, samples, 1))
        chunk += run
    return _box(
        b"stbl",
        track.sample_description,
        _full_box(
            b"stts",
            0,
            0,
            struct.pack(">I", len(durations)),
            *(struct.pack(">II", run, value) for run, value in durations),
        ),
        _full_box(b"stsc", 0, 0, struct.pack(">I", len(chunk_runs)), *chunk_runs),
        _full_box(
            b"stsz",
            0,
            0,
            struct.pack(">II", 0, len(sizes)),
            struct.pack(f">{len(sizes)}I", *sizes),
        ),
        _full_box(
            b"co64" if large else b"stco",
            0,
            0,
            struct.pack(">I", len(offsets)),
            struct.pack(f">{len(offsets)}{'Q' if large else 'I'}", *offsets),
        ),
    )


def _moov(track: AudioTrack, fragments: Sequence[Fragment], first_offset: int) -> bytes:
    duration = sum(d for f in fragments for d in f.sample_durations)
    wide = duration > _UINT32_MAX
    times = struct.pack(">QQ" if wide else ">II", 0, 0)
    stored = struct.pack(">Q" if wide else ">I", duration)
    # The movie keeps the track's timescale, so what plays needs no rescaling.
    start = min(track.media_start, duration)
    played = struct.pack(">Q" if wide else ">I", duration - start)
    edit = (
        [
            _box(
                b"edts",
                _full_box(
                    b"elst",
                    wide,
                    0,
                    struct.pack(">I", 1),
                    played,
                    struct.pack(">q" if wide else ">i", start),
                    struct.pack(">I", 0x10000),
                ),
            )
        ]
        if start
        else []
    )
    minf = _box(
        b"minf",
        _full_box(b"smhd", 0, 0, bytes(4)),
        _box(
            b"dinf",
            _full_box(b"dref", 0, 0, struct.pack(">I", 1), _full_box(b"url ", 0, 1)),
        ),
        _stbl(track, fragments, first_offset),
    )
    mdia = _box(
        b"mdia",
        # 0x55C4 is "und": the language nobody stated.
        _full_box(
            b"mdhd",
            wide,
            0,
            times,
            struct.pack(">I", track.timescale),
            stored,
            struct.pack(">HH", 0x55C4, 0),
        ),
        _full_box(
            b"hdlr", 0, 0, bytes(4), _AUDIO_HANDLER, bytes(12), b"SoundHandler\0"
        ),
        minf,
    )
    trak = _box(
        b"trak",
        # Enabled and in the movie.
        _full_box(
            b"tkhd",
            wide,
            3,
            times,
            struct.pack(">II", 1, 0),
            played,
            bytes(8),
            struct.pack(">HHHH", 0, 0, 0x0100, 0),
            _MATRIX,
            bytes(8),
        ),
        *edit,
        mdia,
    )
    mvhd = _full_box(
        b"mvhd",
        wide,
        0,
        times,
        struct.pack(">I", track.timescale),
        played,
        struct.pack(">IH", 0x10000, 0x0100),
        bytes(10),
        _MATRIX,
        bytes(24),
        struct.pack(">I", 2),
    )
    return _box(b"moov", mvhd, trak)


def progressive_header(track: AudioTrack, fragments: Sequence[Fragment]) -> bytes:
    """Everything of the file that precedes its samples.

    The samples follow it fragment by fragment, each fragment's
    ``payload_size`` bytes read from its ``payload_offset``, with nothing
    between them: the file is this header and those bytes, and its length the
    sum of theirs.

    @param fragments The fragments in playing order; one without samples
        takes up no room in the file.
    """
    fragments = [fragment for fragment in fragments if fragment.sample_sizes]
    ftyp = _box(b"ftyp", b"isom", struct.pack(">I", 0x200), b"isomiso2mp41")
    payload = sum(fragment.payload_size for fragment in fragments)
    large = payload + 16 > _UINT32_MAX
    mdat = (
        struct.pack(">I4sQ", 1, b"mdat", payload + 16)
        if large
        else struct.pack(">I4s", payload + 8, b"mdat")
    )
    # The chunk offsets count the header they sit in, whose length they do not
    # change unless they outgrow 32 bits; one more pass settles that.
    first_offset = 0
    for _ in range(3):
        moov = _moov(track, fragments, first_offset)
        settled = len(ftyp) + len(moov) + len(mdat)
        if settled == first_offset:
            break
        first_offset = settled
    return ftyp + moov + mdat
