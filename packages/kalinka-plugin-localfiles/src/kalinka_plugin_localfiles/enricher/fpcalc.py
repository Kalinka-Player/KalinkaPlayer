"""Running ``fpcalc``, the Chromaprint program that fingerprints audio.

It fingerprints the first two minutes. Reading a file from a pipe it takes
only the bytes for those, where a copy it can open by name takes them all.
"""

import fcntl
import os
import select
import struct
import subprocess
from contextlib import contextmanager, suppress
from typing import BinaryIO, Callable, Iterator, Optional

from mutagen import MutagenError
from mutagen.mp3 import BitrateMode, MPEGInfo

#: How long fpcalc may go without taking any audio or finishing.
_STALLED_S = 30

#: One read of the source, and what the pipe holds, so that fpcalc decodes
#: one piece while the next is on its way.
_PIECE = 1024 * 1024

_MP4_INDEX = b"moov"
_MP4_AUDIO = b"mdat"
_MP4_BOX = struct.Struct(">I4sQ")
_MP4_LONG_BOX = 1
#: Only so that a damaged file cannot keep the search going.
_MP4_MAX_BOXES = 32


class FpcalcUnavailable(Exception):
    """fpcalc could not be started, which says nothing about the track."""


def streamable(source: BinaryIO, media_type: Optional[str]) -> bool:
    """Whether a stream of the file does as well as the file itself.

    fpcalc has to jump around in Musepack, and in an MP4 whose index comes
    after the audio. The length of raw AAC, and of an MP3 that does not state
    it, is an estimate that fpcalc makes from the size of the file.

    @param source The open file. It is left at its start.
    @raise OSError If the file cannot be read.
    """
    if media_type in ("audio/x-musepack", "audio/aac"):
        return False
    if media_type == "audio/mp4":
        streams = _index_comes_first(source)
    elif media_type == "audio/mpeg":
        streams = _states_its_length(source)
    else:
        return True
    source.seek(0)
    return streams


def _states_its_length(source: BinaryIO) -> bool:
    """@note Misses a header from a rare encoder, which only costs a copy."""
    try:
        return MPEGInfo(source).bitrate_mode != BitrateMode.UNKNOWN
    except MutagenError:
        return False


def _index_comes_first(source: BinaryIO) -> bool:
    at = 0
    for _ in range(_MP4_MAX_BOXES):
        source.seek(at)
        header = source.read(_MP4_BOX.size)
        if len(header) < _MP4_BOX.size:
            return False
        size, kind, long_size = _MP4_BOX.unpack(header)
        if kind in (_MP4_INDEX, _MP4_AUDIO):
            return kind == _MP4_INDEX
        at += long_size if size == _MP4_LONG_BOX else size
    return False


def fingerprint_file(binary: str, path: str) -> subprocess.CompletedProcess:
    """What fpcalc printed for a file on this filesystem.

    @note A damaged file makes it exit non-zero after it has already printed
        the fingerprint it built, and that is worth keeping.
    @raise FpcalcUnavailable If fpcalc could not be started.
    @raise subprocess.TimeoutExpired If it took too long.
    """
    with _starting():
        return subprocess.run(
            [binary, "-json", path],
            capture_output=True,
            text=True,
            timeout=_STALLED_S,
        )


def fingerprint_stream(
    binary: str, source: BinaryIO, before_piece: Callable[[], None] = lambda: None
) -> subprocess.CompletedProcess:
    """What fpcalc printed for a file handed to it through a pipe, reading
    ``source`` no further than fpcalc wants it.

    @param before_piece Called before each read of ``source``. What it raises
        stops fpcalc and is raised here.
    @note The duration it prints is not to be relied on. It is 0, or that of
        the part it read, where the start of the file does not tell it.
    @raise FpcalcUnavailable If fpcalc could not be started.
    @raise OSError If ``source`` cannot be read.
    @raise subprocess.TimeoutExpired If fpcalc stalled. A slow source does
        not count against it.
    """
    with _starting():
        process = subprocess.Popen(
            [binary, "-json", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
    with process:
        try:
            _feed(process, source, before_piece)
            out, err = process.communicate(timeout=_STALLED_S)
        except BaseException:
            process.kill()
            raise
    return subprocess.CompletedProcess(
        process.args,
        process.returncode,
        out.decode(errors="replace"),
        err.decode(errors="replace"),
    )


def _feed(
    process: subprocess.Popen, source: BinaryIO, before_piece: Callable[[], None]
) -> None:
    """Hand ``source`` over until it ends or fpcalc has heard enough."""
    pipe = process.stdin
    os.set_blocking(pipe.fileno(), False)
    # The system may refuse, and a small pipe only makes it slower.
    with suppress(AttributeError, OSError):
        fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, _PIECE)
    room = select.poll()
    room.register(pipe, select.POLLOUT)
    before_piece()
    while piece := source.read(_PIECE):
        left = memoryview(piece)
        while left:
            if not room.poll(_STALLED_S * 1000):
                raise subprocess.TimeoutExpired(process.args, _STALLED_S)
            # Around the write alone: a share can drop with the same error.
            try:
                left = left[pipe.write(left) or 0 :]
            except BrokenPipeError:
                return
        before_piece()


@contextmanager
def _starting() -> Iterator[None]:
    """Keeps the ``FileNotFoundError`` of a missing binary from being taken
    for the one a missing track raises."""
    try:
        yield
    except FileNotFoundError as e:
        raise FpcalcUnavailable(
            "fpcalc (chromaprint) not found. Please install chromaprint."
        ) from e
    except OSError as e:
        raise FpcalcUnavailable(f"Could not run fpcalc: {e}") from e
