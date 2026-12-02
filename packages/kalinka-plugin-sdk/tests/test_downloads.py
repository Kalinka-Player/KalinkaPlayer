"""A download gives up on a connection that stops sending, and on a body that
is cut short or runs on, rather than hold its thread for ever or keep a file
that is not whole."""

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from kalinka_plugin_sdk.downloads import download_file

# Over one read, so a stall can come after part of the body is on disk.
PAYLOAD = bytes(range(256)) * 6144
STALL_S = 0.5
# How long the server keeps a stalled connection open; a download that waits
# for it has no timeout.
HOLD_S = 30
WITHIN_S = 10


@pytest.fixture
def served():
    """Answers every request with ``status`` and ``body``, under a
    Content-Length of ``length`` (none when None), then, with ``hold``, keeps
    the connection open sending nothing more."""
    answer = SimpleNamespace(
        status=200, body=PAYLOAD, length=len(PAYLOAD), hold=False, url=""
    )
    released = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(answer.status)
            if answer.length is not None:
                self.send_header("Content-Length", str(answer.length))
            self.end_headers()
            self.wfile.write(answer.body)
            if answer.hold:
                released.wait(HOLD_S)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        answer.url = f"http://127.0.0.1:{server.server_port}/model.onnx"
        try:
            yield answer
        finally:
            released.set()
            server.shutdown()


@pytest.fixture
def dest(tmp_path):
    return tmp_path / "models" / "model.onnx"


def _part(dest):
    return dest.with_name(dest.name + ".part")


def test_a_whole_body_lands_at_dest(served, dest):
    assert download_file(served.url, str(dest)) is True

    assert dest.read_bytes() == PAYLOAD
    assert not _part(dest).exists()


def test_a_body_without_a_content_length_lands_whole(served, dest):
    served.length = None

    assert download_file(served.url, str(dest)) is True

    assert dest.read_bytes() == PAYLOAD


@pytest.mark.parametrize(
    "sent", [1000, len(PAYLOAD) - 1000], ids=["in-the-first-read", "in-a-later-read"]
)
def test_a_body_that_stops_coming_is_given_up_within_the_timeout(served, dest, sent):
    served.body = PAYLOAD[:sent]
    served.hold = True

    started = time.monotonic()
    assert download_file(served.url, str(dest), timeout_s=STALL_S) is False

    assert time.monotonic() - started < WITHIN_S
    assert not dest.exists()
    assert not _part(dest).exists()


def test_a_body_shorter_than_its_content_length_is_refused(served, dest):
    served.body = PAYLOAD[: len(PAYLOAD) // 2]

    assert download_file(served.url, str(dest)) is False

    assert not dest.exists()
    assert not _part(dest).exists()


def test_a_body_running_over_max_bytes_is_refused(served, dest):
    served.length = None

    assert download_file(served.url, str(dest), max_bytes=len(PAYLOAD) - 1) is False

    assert not dest.exists()
    assert not _part(dest).exists()


def test_a_length_announced_over_max_bytes_is_refused_before_the_body(served, dest):
    served.length = 10**12
    served.body = b""
    served.hold = True

    started = time.monotonic()
    assert (
        download_file(served.url, str(dest), timeout_s=HOLD_S, max_bytes=10**9) is False
    )

    assert time.monotonic() - started < WITHIN_S
    assert not _part(dest).exists()


def test_a_body_of_exactly_max_bytes_lands(served, dest):
    assert download_file(served.url, str(dest), max_bytes=len(PAYLOAD)) is True

    assert dest.read_bytes() == PAYLOAD


def test_an_error_answer_is_a_failure(served, dest):
    served.status = 404
    served.body = b"Not Found"
    served.length = len(served.body)

    assert download_file(served.url, str(dest)) is False

    assert not dest.exists()


def test_a_local_file_address_is_copied_whole(tmp_path, dest):
    """As urlretrieve did, for an index kept on the streamer itself."""
    published = tmp_path / "published.onnx"
    published.write_bytes(PAYLOAD)

    assert download_file(published.as_uri(), str(dest)) is True

    assert dest.read_bytes() == PAYLOAD


def test_a_part_left_by_a_killed_download_is_replaced(served, dest):
    dest.parent.mkdir()
    _part(dest).write_bytes(b"stale" * 1000000)

    assert download_file(served.url, str(dest)) is True

    assert dest.read_bytes() == PAYLOAD
    assert not _part(dest).exists()


def test_a_failed_download_leaves_dest_as_it_was(served, dest):
    dest.parent.mkdir()
    dest.write_bytes(b"earlier")
    served.body = PAYLOAD[:1000]

    assert download_file(served.url, str(dest)) is False

    assert dest.read_bytes() == b"earlier"
