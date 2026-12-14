"""The renderer's DASH fixtures behind a pretend media store, for httpx.

The fixtures are the ones the native renderer's own DASH tests play
(``packages/kalinka-renderer/tests/data/dash``), so both sides read the same
streams.
"""

import asyncio
import struct
from pathlib import Path
from typing import Optional

import httpx

FIXTURES = (
    Path(__file__).resolve().parents[2] / "kalinka-renderer" / "tests" / "data" / "dash"
)
HOST = "https://store.test"


def top_level_boxes(data: bytes):
    """Each top-level box as its type and body; the fixtures use no 64-bit sizes."""
    at = 0
    while at < len(data):
        size, kind = struct.unpack_from(">I4s", data, at)
        yield kind, data[at + 8 : at + size]
        at += size


class DashStore:
    """Serves one fixture under a path that starts with a token, as a signed
    link would carry one: a link with another token is refused."""

    def __init__(self, name: str):
        self.files = {
            path.name: path.read_bytes() for path in (FIXTURES / name).iterdir()
        }
        self.token = "t1"
        self.honour_ranges = True
        #: Each request as the file asked for and its Range header.
        self.requests: list[tuple[str, Optional[str]]] = []
        #: How many times the manifest was handed out.
        self.manifests = 0
        #: Answers this status to media requests while set.
        self.failing: Optional[int] = None
        #: Statuses the next media requests are answered with, one each.
        self.fail_next: list[int] = []
        #: How long each named file takes to answer, in seconds.
        self.delays: dict[str, float] = {}
        #: The files that were answered in full, delay and all.
        self.served: list[str] = []
        #: The most bytes one answer carries, whatever range was asked for.
        self.max_body: Optional[int] = None

    @property
    def manifest_url(self) -> str:
        return f"{HOST}/{self.token}/manifest.mpd"

    async def load_manifest(self) -> tuple[bytes, str]:
        self.manifests += 1
        return self.files["manifest.mpd"], self.manifest_url

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._serve))

    def segments(self) -> list[bytes]:
        return [
            self.files[name] for name in sorted(self.files) if name.startswith("chunk")
        ]

    def sample_bytes(self) -> bytes:
        """Every segment's media data, end to end: the audio of the whole stream."""
        return b"".join(
            body
            for segment in self.segments()
            for kind, body in top_level_boxes(segment)
            if kind == b"mdat"
        )

    async def _serve(self, request: httpx.Request) -> httpx.Response:
        _, token, name = request.url.path.split("/")
        range_header = request.headers.get("range")
        self.requests.append((name, range_header))
        if name != "manifest.mpd":
            if self.fail_next:
                return httpx.Response(self.fail_next.pop(0))
            if self.failing is not None:
                return httpx.Response(self.failing)
        if token != self.token:
            return httpx.Response(403)
        data = self.files.get(name)
        if data is None:
            return httpx.Response(404)
        await asyncio.sleep(self.delays.get(name, 0))
        self.served.append(name)
        if not range_header or not self.honour_ranges:
            return httpx.Response(200, content=data)
        first, _, last = range_header.removeprefix("bytes=").partition("-")
        start = int(first)
        end = min(int(last), len(data) - 1) if last else len(data) - 1
        if self.max_body is not None:
            end = min(end, start + self.max_body - 1)
        return httpx.Response(
            206,
            content=data[start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"},
        )
