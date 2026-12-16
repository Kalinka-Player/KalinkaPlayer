"""A stand-in for a Kalinka server's read-only API, on loopback.

Tests give it the answer for each path; every request it got is kept with
its method and parsed query parameters, so a test can say exactly what was
asked.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Tuple, Union

Body = Union[dict, list, str, bytes]


@dataclass
class Reply:
    """What the server answers: a status, a body (JSON unless str or bytes)
    and how long it waits first."""

    body: Body = field(default_factory=dict)
    status: int = 200
    delay_s: float = 0.0


Route = Callable[[Dict[str, List[str]]], Reply]


def track(track_id: str, title: str, artist: str = "", album: str = "") -> dict:
    """A track section as localfiles serialises it."""
    return {
        "id": track_id, "name": title, "subname": artist, "can_browse": False, "can_add": True,
        "track": {
            "id": track_id, "title": title, "duration": 200,
            "performer": {"id": "kalinka:localfiles:artist:a", "name": artist},
            "album": {"id": "kalinka:localfiles:album:b", "title": album, "genres": []},
        },
    }


def card(*tracks: dict, name: str = "From my library") -> dict:
    """A suggestions answer: one card whose sections are the tracks."""
    return {
        "offset": 0, "limit": 20, "total": 1,
        "items": [{"id": "kalinka:localfiles:catalog:ai_search:tracks", "name": name,
                   "can_browse": False, "can_add": False, "sections": list(tracks)}],
    }


EMPTY_LIST = {"offset": 0, "limit": 0, "total": 0, "items": []}


class FakeKalinka:
    """Serves ``routes`` (path -> answer) until closed."""

    def __init__(self, routes: Dict[str, Union[Reply, Route]]) -> None:
        self.routes = routes
        self.requests: List[Tuple[str, str, Dict[str, List[str]]]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 — the http.server hook
                url = urllib.parse.urlsplit(self.path)
                params = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                fake.requests.append((self.command, url.path, params))
                route = fake.routes.get(url.path)
                reply = Reply({"detail": "Not Found"}, 404) if route is None else (
                    route(params) if callable(route) else route)
                time.sleep(reply.delay_s)
                body = reply.body
                if isinstance(body, (dict, list)):
                    body = json.dumps(body)
                payload = body.encode("utf-8") if isinstance(body, str) else body
                try:
                    self.send_response(reply.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass

            do_POST = do_PUT = do_DELETE = do_GET  # noqa: N815

            def log_message(self, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def searches(self) -> List[Dict[str, List[str]]]:
        return [params for _, path, params in self.requests if path == "/ai_search"]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "FakeKalinka":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
