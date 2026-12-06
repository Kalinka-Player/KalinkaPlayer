"""Sample-accurate track windows on a CD image, served as seekable PCM WAV."""

import io
import json
import os
import struct
from contextlib import ExitStack
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class CueSegment:
    start: int
    end: int
    rate: int
    channels: int
    dtype: str
    number: int | None = None

    @property
    def width(self) -> int:
        return _WIDTH[self.dtype]

    def track_id(self, file_id: str) -> str:
        if self.number is not None:
            return f"{file_id}_cue_{self.number}"
        return f"{file_id}_cue_{self.start}_{self.end}_{self.rate}"

    def encode(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def decode(cls, value: str) -> "CueSegment":
        return cls(**json.loads(value))

    @property
    def alignment(self) -> int:
        return self.channels * self.width

    @property
    def data_size(self) -> int:
        return (self.end - self.start) * self.alignment

    def header(self, source_bits: int | None = None) -> bytes:
        encoding = 3 if self.dtype.startswith("float") else 1
        bits = self.width * 8
        extensible = self.dtype == "int32" and source_bits in (16, 24)
        fmt = struct.pack(
            "<HHIIHH", 0xfffe if extensible else encoding, self.channels, self.rate,
            self.rate * self.alignment, self.alignment, bits,
        )
        if extensible:
            # libsndfile left-aligns the source bits in its int32 output.
            fmt += struct.pack("<HHI", 22, source_bits, 0) + _PCM_GUID
        return (
            struct.pack("<4sI4s4sI", b"RIFF", 20 + len(fmt) + self.data_size, b"WAVE", b"fmt ", len(fmt))
            + fmt + struct.pack("<4sI", b"data", self.data_size)
        )


_PCM_GUID = bytes.fromhex("0100000000001000800000aa00389b71")


_WIDTH = {"int16": 2, "int32": 4, "float32": 4, "float64": 8}


def _pcm_dtype(subtype: str) -> str:
    if subtype == "FLOAT":
        return "float32"
    if subtype == "DOUBLE":
        return "float64"
    return "int16" if subtype in {"PCM_16", "PCM_U8", "PCM_S8"} else "int32"


def image_geometry(storage, path):
    """Sample count and PCM format, including the fractional last second."""
    if path.lower().endswith(".bin"):
        size = storage.stat(path).size
        if size % 2352:
            raise ValueError("Incomplete CD audio sector")
        return size // 4, 44100, 2, "int16"

    import soundfile as sf

    with storage.open(path) as audio, sf.SoundFile(audio) as decoder:
        if decoder.channels not in (1, 2):
            raise ValueError("The WAV renderer requires mono or stereo")
        return len(decoder), decoder.samplerate, decoder.channels, _pcm_dtype(decoder.subtype)


class _DecodedPCM:
    """A byte cursor over libsndfile's frame-oriented decoder."""

    def __init__(self, storage, path):
        import soundfile as sf

        with ExitStack() as stack:
            audio = stack.enter_context(storage.open(path))
            self.decoder = stack.enter_context(sf.SoundFile(audio))
            self.dtype = _pcm_dtype(self.decoder.subtype)
            self.align = self.decoder.channels * _WIDTH[self.dtype]
            self.stack = stack.pop_all()
        self.position = 0
        self.next_frame = 0
        self.pending = b""

    def close(self):
        self.stack.close()

    def tell(self):
        return self.position

    def seek(self, offset, whence=os.SEEK_SET):
        if whence != os.SEEK_SET or offset < 0:
            raise ValueError("Expected an absolute PCM byte offset")
        if self.position != offset:
            self.pending = b""
        self.position = offset
        return offset

    def read(self, size):
        prefix, self.pending = self.pending[:size], self.pending[size:]
        self.position += len(prefix)
        size -= len(prefix)
        if not size:
            return prefix
        frame, skip = divmod(self.position, self.align)
        if self.next_frame != frame:
            self.decoder.seek(frame)
        frames = (skip + size + self.align - 1) // self.align
        decoded = bytes(self.decoder.buffer_read(frames, dtype=self.dtype))
        self.next_frame = frame + len(decoded) // self.align
        data = decoded[skip:skip + size]
        self.pending = decoded[skip + size:]
        self.position += len(data)
        return prefix + data


def open_pcm(storage, path):
    if path.lower().endswith(".bin"):
        return storage.open(path, read_ahead_bytes=0)
    return _DecodedPCM(storage, path)


class CueWave(io.RawIOBase):
    """One track-relative HTTP/analysis cursor borrowing a disc-wide PCM reader."""

    def __init__(self, segment, pcm, *, header=None):
        self.pcm = pcm
        self.segment = segment
        self.header = segment.header() if header is None else header
        self.size = len(self.header) + segment.data_size
        self.position = 0

    def close(self):
        if not self.closed:
            try:
                self.pcm.close()
            finally:
                super().close()

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=os.SEEK_SET):
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self.position, os.SEEK_END: self.size}[whence]
        if base + offset < 0:
            raise ValueError("Negative WAV byte offset")
        self.position = base + offset
        return self.position

    def read(self, size=-1):
        remaining = max(0, self.size - self.position)
        size = remaining if size < 0 else min(size, remaining)
        prefix = self.header[self.position:self.position + size]
        self.position += len(prefix)
        size -= len(prefix)
        if not size:
            return prefix
        offset = self.segment.start * self.segment.alignment + self.position - len(self.header)
        if self.pcm.tell() != offset:
            self.pcm.seek(offset)
        data = self.pcm.read(size)
        self.position += len(data)
        return prefix + data

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)
