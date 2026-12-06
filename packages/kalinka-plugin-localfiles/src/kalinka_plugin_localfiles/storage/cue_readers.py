"""One disc reader shared by the independent ranges a renderer prefetches."""

import io
import os
import threading
from collections import OrderedDict
from weakref import WeakValueDictionary

from ..cue_audio import CueWave, open_pcm
from .reader_pool import ReaderPool


class _DiscReader(io.RawIOBase):
    # Keep the blocks either side of a track change. Requests can overlap,
    # or a renderer can probe the next track before finishing the last.
    BLOCK = 512 * 1024

    def __init__(self, storage, path):
        self.source = open_pcm(storage, path)
        self.position = 0
        self.blocks = OrderedDict()
        self.fd = None
        if path.lower().endswith(".bin") and storage.local_path(path) is not None:
            try:
                self.fd = self.source.fileno()
            except (AttributeError, io.UnsupportedOperation):
                pass

    def tell(self):
        return self.position

    def seek(self, offset, whence=os.SEEK_SET):
        if whence != os.SEEK_SET or offset < 0:
            raise ValueError("Expected an absolute disc offset")
        self.position = offset
        return offset

    def _block(self, start):
        if start in self.blocks:
            self.blocks.move_to_end(start)
            return self.blocks[start]
        if self.fd is None and self.source.tell() != start:
            self.source.seek(start)
        block = bytearray()
        while len(block) < self.BLOCK:
            missing = self.BLOCK - len(block)
            chunk = (
                os.pread(self.fd, missing, start + len(block))
                if self.fd is not None else self.source.read(missing)
            )
            if not chunk:
                break
            block.extend(chunk)
        self.blocks[start] = block
        if len(self.blocks) > 3:
            self.blocks.popitem(last=False)
        return block

    def read(self, size):
        data = bytearray()
        while len(data) < size:
            start = self.position // self.BLOCK * self.BLOCK
            block = self._block(start)
            offset = self.position - start
            chunk = block[offset:offset + size - len(data)]
            if not chunk:
                break
            data.extend(chunk)
            self.position += len(chunk)
        return bytes(data)

    def close(self):
        if not self.closed:
            try:
                self.source.close()
            finally:
                super().close()


class CueReaders(ReaderPool):
    def __init__(self, storage, timeout):
        super().__init__(lambda path: _DiscReader(storage, path), reopen_timeout_s=timeout)
        self._guards = WeakValueDictionary()
        self._guards_lock = threading.Lock()

    def wave(self, path, size, segment, measured, header):
        with self._guards_lock:
            guard = self._guards.get(path)
            if guard is None:
                guard = self._guards[path] = threading.Lock()
        return CueWave(segment, _Cursor(self, path, size, measured, guard), header=header)


class _Cursor(io.RawIOBase):
    """Borrow the disc for a read, then let the next HTTP response use it."""

    def __init__(self, pool, path, size, measured, guard):
        self.pool, self.path, self.size = pool, path, size
        self.measured = measured
        self.guard = guard
        self.position = 0

    def tell(self):
        return self.position

    def seek(self, offset):
        self.position = offset
        return offset

    def read(self, size):
        with self.guard, self.pool.lend(
            self.path, self.size, measured=self.measured,
        ) as reader:
            reader.seek(self.position)
            data = reader.read(size)
            self.measured = False
        self.position += len(data)
        return data
