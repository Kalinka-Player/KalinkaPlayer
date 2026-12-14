"""What /queue/ws writes to the log a user sends for support.

The app closes the socket on every reconnect, often while an event is on its
way, so a client leaving is routine and may cost no more than a debug line.
A send that fails for any other reason is an error, and says what it was.
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager

import pytest
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState
from uvicorn.protocols.utils import ClientDisconnected

from kalinka_server.queue_ws_handler import handle_websocket_connection

LOGGER = "queue_ws_handler"


class _Event:
    def model_dump_json(self) -> str:
        return '{"event_type": "replay_event"}'


class _Bus:
    """An event bus with one event for each client, then nothing."""

    @asynccontextmanager
    async def stream(self, event_types):
        async def events():
            yield _Event()
            await asyncio.Event().wait()

        yield events()


class _Queue:
    def __init__(self):
        self.calls = []

    async def next(self):
        self.calls.append(("next",))

    async def seek(self, position_ms):
        self.calls.append(("seek", position_ms))


class _Socket:
    """A client whose commands are ``commands``, and whose socket fails the
    first send with ``error``, with ``closed`` the side Starlette's state
    shows closed by then."""

    def __init__(self, error=None, closed=None, commands=()):
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED
        self.sent = []
        self.closed = False
        self._error = error
        self._closed_side = closed
        self._commands = list(commands)

    async def accept(self):
        pass

    async def send_text(self, text):
        if self._error is None:
            self.sent.append(text)
            return
        if self._closed_side is not None:
            setattr(self, self._closed_side, WebSocketState.DISCONNECTED)
        raise self._error

    async def receive_json(self):
        if self._commands:
            command = self._commands.pop(0)
            if isinstance(command, Exception):
                raise command
            return command
        await asyncio.Event().wait()

    async def close(self):
        self.closed = True


def _client_closing_mid_send() -> WebSocket:
    """Starlette's own socket over an ASGI server whose client has gone, as
    uvicorn reports it to a send."""
    connect = asyncio.Queue()
    connect.put_nowait({"type": "websocket.connect"})

    async def send(message):
        if message["type"] == "websocket.send":
            raise ClientDisconnected()

    return WebSocket({"type": "websocket", "headers": []}, connect.get, send)


def _records(caplog, level=logging.DEBUG):
    return [r for r in caplog.records if r.name == LOGGER and r.levelno >= level]


@pytest.fixture(autouse=True)
def _debug(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)


async def _serve(socket, queue=None):
    await asyncio.wait_for(
        handle_websocket_connection(socket, _Bus(), queue or _Queue()), 2
    )


async def _serve_until(socket, queue, done) -> bool:
    """Serves ``socket`` until ``done()``, and says whether it was open then."""
    connection = asyncio.create_task(handle_websocket_connection(socket, _Bus(), queue))
    try:
        for _ in range(100):
            if done():
                return not socket.closed
            await asyncio.sleep(0.01)
        raise AssertionError("the connection never got that far")
    finally:
        connection.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connection


async def test_a_client_closing_mid_send_leaves_one_debug_line(caplog):
    await _serve(_client_closing_mid_send())

    assert [(r.levelno, r.getMessage()) for r in _records(caplog)] == [
        (logging.DEBUG, "Queue client left while an event was on its way")
    ]


@pytest.mark.parametrize(
    "error, closed",
    [
        (WebSocketDisconnect(code=1006), None),
        (
            RuntimeError(
                "Unexpected ASGI message 'websocket.send', after sending "
                "'websocket.close' or response already completed."
            ),
            "client_state",
        ),
        (
            RuntimeError('Cannot call "send" once a close message has been sent.'),
            "application_state",
        ),
    ],
    ids=["refused by the transport", "after the client closed", "after closing"],
)
async def test_a_send_to_a_client_that_left_is_not_an_error(caplog, error, closed):
    await _serve(_Socket(error, closed))

    assert not _records(caplog, logging.INFO)
    assert _records(caplog)


@pytest.mark.parametrize(
    "error, logged",
    [
        (RuntimeError("boom"), "Error sending events: RuntimeError: boom"),
        (TypeError(), "Error sending events: TypeError: "),
    ],
)
async def test_any_other_send_failure_is_an_error_naming_its_type(
    caplog, error, logged
):
    await _serve(_Socket(error))

    assert [(r.levelno, r.getMessage()) for r in _records(caplog, logging.INFO)] == [
        (logging.ERROR, logged)
    ]


async def test_a_client_that_disconnects_leaves_only_debug_lines(caplog):
    connect = asyncio.Queue()
    for message in (
        {"type": "websocket.connect"},
        {"type": "websocket.disconnect", "code": 1000},
    ):
        connect.put_nowait(message)

    async def send(message):
        pass

    await _serve(WebSocket({"type": "websocket", "headers": []}, connect.get, send))

    assert not _records(caplog, logging.INFO)


@pytest.mark.parametrize(
    "command, named, detail",
    [
        ({"command": "seek"}, "'seek'", "seek.position_ms: Field required"),
        ({"command": "jump"}, "'jump'", "does not match any of the expected tags"),
        ({"index": 2}, "None", "Unable to extract tag"),
    ],
)
async def test_a_command_that_does_not_validate_is_a_warning_and_ignored(
    caplog, command, named, detail
):
    socket = _Socket(commands=[command, {"command": "next"}])
    queue = _Queue()

    still_open = await _serve_until(socket, queue, lambda: queue.calls)

    assert still_open
    assert queue.calls == [("next",)]
    [warning] = _records(caplog, logging.INFO)
    assert warning.levelno == logging.WARNING
    assert warning.getMessage().startswith(f"Ignored a queue command {named} ")
    assert detail in warning.getMessage()


@pytest.mark.parametrize(
    "error, named",
    [
        (json.JSONDecodeError("Expecting value", "pause", 0), "JSONDecodeError"),
        (KeyError("text"), "KeyError"),
    ],
    ids=["not JSON", "a binary frame"],
)
async def test_a_message_that_is_not_json_text_is_a_warning_and_ignored(
    caplog, error, named
):
    socket = _Socket(commands=[error, {"command": "next"}])
    queue = _Queue()

    still_open = await _serve_until(socket, queue, lambda: queue.calls)

    assert still_open
    assert queue.calls == [("next",)]
    [warning] = _records(caplog, logging.INFO)
    assert warning.levelno == logging.WARNING
    assert warning.getMessage().startswith(
        f"Ignored a queue message that is not JSON text: {named}"
    )


async def test_a_valid_command_still_reaches_the_queue(caplog):
    queue = _Queue()

    await _serve_until(
        _Socket(commands=[{"command": "seek", "position_ms": 1500}]),
        queue,
        lambda: queue.calls,
    )

    assert queue.calls == [("seek", 1500)]
    assert not _records(caplog, logging.INFO)
