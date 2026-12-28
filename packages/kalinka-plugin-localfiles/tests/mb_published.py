"""Publishes a local MusicBrainz copy on this machine, as GitHub does the real one."""

import hashlib
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import zstandard

PART = 10_000


class Published:
    """A copy published by a server on this machine."""

    def __init__(self, folder):
        self.folder = folder
        self.asked = []
        outer = self

        class Handler(SimpleHTTPRequestHandler):
            def log_message(self, *_args):
                outer.asked.append(self.path.strip("/"))

        self._server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(Handler, directory=str(folder))
        )
        self.address = f"http://127.0.0.1:{self._server.server_port}"
        self.url = f"{self.address}/manifest.json"
        threading.Thread(
            target=self._server.serve_forever, args=(0.01,), daemon=True
        ).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def publish(self, copy, name="p", **changes):
        write_publication(self.folder, self.address, copy, name, **changes)


def write_publication(folder, address, copy, name="p", **changes):
    """Write ``copy`` to ``folder`` as the parts and the manifest.json that a
    server at ``address`` is to hand out. ``changes`` go into the manifest."""
    parts = []
    for start in range(0, len(copy), PART):
        raw = copy[start : start + PART]
        packed = zstandard.ZstdCompressor().compress(raw)
        file = f"{name}{len(parts)}"
        (folder / file).write_bytes(packed)
        parts.append(
            {
                "url": f"{address}/{file}",
                "size": len(raw),
                "sha256": hashlib.sha256(packed).hexdigest(),
            }
        )
    manifest = {
        "format": 1,
        "version": "2026-12-16",
        "size": len(copy),
        "sha256": hashlib.sha256(copy).hexdigest(),
        "parts": parts,
        **changes,
    }
    (folder / "manifest.json").write_text(json.dumps(manifest))
