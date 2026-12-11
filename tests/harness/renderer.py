"""A renderer on the real wire: the websocket the kalinka-renderer binary uses.

It registers, accepts the one playback session the server offers it, and
answers commands with the server's own model of the native player, the
SimulatedPlayer its demo output plays on: a source enqueued onto an idle graph
starts, from its start offset; removing the playing source hands over to the
next one queued; pause, resume, seek, clear and stop come back as the playback
states the native player reports. The position runs on the wall clock while it
plays, and a track never ends on its own. Its link can drop and come back, the
session kept as the native renderer keeps it, or the renderer can come back
restarted, without one.

It records every source it is told to play — which is how a test learns the
address the server hands out for a track, since that address is minted per
renderer against the one it dialed in on.
"""

from __future__ import annotations

import contextlib
import queue
import socket
import threading
import time
import uuid
from typing import Any, Optional

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from kalinka_server.renderer_proto import renderer_pb2 as pb
from kalinka_server.renderer_state import StateChange
from kalinka_server.renderer_ws_handler import PROTOCOL_VERSION
from kalinka_server.simulated_player import LoopClock, SimulatedPlayer

_HANDSHAKE_TIMEOUT_S = 30.0


def _length_unknown(source_token: str) -> None:
    return None


class FakeRenderer:
    RENDERER_ID = "kalinka-test-renderer"

    def __init__(self, base_url: str) -> None:
        self._url = base_url.replace("http://", "ws://", 1) + "/renderer/ws"
        self._link = contextlib.ExitStack()
        self._ws = None
        self._pump: Optional[threading.Thread] = None
        self._sending = threading.Lock()
        self._instance_id = str(uuid.uuid4())
        self._session_id: Optional[str] = None
        self._message_id = 0
        # With no length known the player arms no timer, which would need a loop.
        self._player = SimulatedPlayer(self._report, _length_unknown, LoopClock())
        self.welcome: Optional[pb.Welcome] = None
        self.sources: queue.Queue[pb.Source] = queue.Queue()

    def __enter__(self) -> "FakeRenderer":
        self._connect()
        return self

    def __exit__(self, *exc_info) -> None:
        env = self._envelope()
        env.goodbye.reason = pb.Goodbye.REASON_SHUTDOWN
        try:
            self._send(env)
        except (ConnectionClosed, OSError):
            pass
        self._link.close()
        self._pump.join(timeout=10)

    @property
    def server_id(self) -> str:
        return self.welcome.server_id

    @property
    def in_session(self) -> bool:
        return self._session_id is not None

    def next_source(self, timeout: float) -> pb.Source:
        """The next source the server asked this renderer to play."""
        return self.sources.get(timeout=timeout)

    def forget_sources(self) -> None:
        """Drop what has been recorded, so the next wait cannot be answered by
        a source command from an earlier one."""
        while True:
            try:
                self.sources.get_nowait()
            except queue.Empty:
                return

    def drop_link(self) -> None:
        """The network goes: the socket dies without a goodbye, and the
        renderer plays on, keeping its session for the link's return."""
        # The server may have closed it first.
        with contextlib.suppress(OSError):
            self._ws.socket.shutdown(socket.SHUT_RDWR)
        self._pump.join(timeout=_HANDSHAKE_TIMEOUT_S)
        # Past here the test's thread alone touches the player and the session.
        if self._pump.is_alive():
            raise RuntimeError("the renderer still answers commands on a dead link")
        self._link.close()

    def reconnect(self, *, restarted: bool = False) -> None:
        """Dial in again after :meth:`drop_link`: still playing, with the
        Hello naming the session kept, or ``restarted`` — a new instance with
        nothing playing and no session."""
        if restarted:
            self._instance_id = str(uuid.uuid4())
            self._session_id = None
            self._player.reset()
        self._connect()

    def _connect(self) -> None:
        self._ws = self._link.enter_context(
            connect(self._url, open_timeout=_HANDSHAKE_TIMEOUT_S)
        )
        try:
            self._send(self._hello())
            deadline = time.monotonic() + _HANDSHAKE_TIMEOUT_S
            self.welcome = None
            while self.welcome is None:
                env = self._receive(deadline - time.monotonic())
                if env.WhichOneof("payload") == "welcome":
                    self.welcome = env.welcome
        except BaseException:
            self._link.close()
            raise
        self._pump = threading.Thread(target=self._run, daemon=True)
        self._pump.start()

    def _run(self) -> None:
        # A link that drops while a command is answered ends the pump too.
        with contextlib.suppress(ConnectionClosed, OSError):
            while True:
                env = self._receive(None)
                payload = env.WhichOneof("payload")
                if payload == "session_open":
                    self._session_id = env.session_open.session_id
                    self._accept_session()
                elif payload == "session_close":
                    self._session_id = None
                    self._player.reset()
                elif payload == "command":
                    self._handle(env.command)
                elif payload == "goodbye":
                    return

    def _handle(self, command: pb.Command) -> None:
        op = command.WhichOneof("op")
        if op in ("set_source", "enqueue_source"):
            self.sources.put(getattr(command, op).source)
        if op == "request_snapshot":
            self._send_snapshot()
        else:
            self._player.apply(command)

    def _accept_session(self) -> None:
        env = self._envelope()
        env.session_open_result.session_id = self._session_id
        env.session_open_result.accepted = True
        self._send(env)
        self._send_snapshot()

    def _send_snapshot(self) -> None:
        snapshot = self._player.snapshot()
        snapshot.volume.supported = False
        snapshot.volume.backend = pb.VOLUME_BACKEND_NONE
        self._report(StateChange.SNAPSHOT, snapshot)

    def _report(self, change: StateChange, message: Any) -> None:
        env = self._envelope()
        getattr(env, change.value).CopyFrom(message)
        self._send(env)

    def _hello(self) -> pb.Envelope:
        env = self._envelope()
        hello = env.hello
        hello.protocol_versions.min = PROTOCOL_VERSION
        hello.protocol_versions.max = PROTOCOL_VERSION
        hello.renderer_id = self.RENDERER_ID
        hello.instance_id = self._instance_id
        hello.friendly_name = "Test renderer"
        hello.software_version = "0.0.0"
        hello.kind = pb.RENDERER_KIND_NATIVE
        hello.platform.os = "linux"
        if self._session_id is not None:
            hello.active_session_id = self._session_id
            hello.session_owner_server_id = self.server_id
        return env

    def _envelope(self) -> pb.Envelope:
        env = pb.Envelope()
        if self._session_id:
            env.session_id = self._session_id
        return env

    def _send(self, env: pb.Envelope) -> None:
        # The pump and the test's thread both send; ids stay unique and in order.
        with self._sending:
            self._message_id += 1
            env.message_id = self._message_id
            self._ws.send(env.SerializeToString())

    def _receive(self, timeout: Optional[float]) -> pb.Envelope:
        env = pb.Envelope()
        env.ParseFromString(self._ws.recv(timeout=timeout))
        return env
