"""A renderer on the real wire: the websocket the kalinka-renderer binary uses.

It registers, accepts the one playback session the server offers it, and
answers commands as the native player's graph does: a source enqueued onto an
idle graph starts, from its start offset; removing the playing source hands
over to the next one queued; pause, resume, seek and stop come back as the
playback states the native player reports. The position runs on the wall clock
while it plays, and a track never ends on its own. Its link can drop and come
back, the session kept as the native renderer keeps it, or the renderer can
come back restarted, without one.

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
from typing import Optional

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from kalinka_server.renderer_proto import renderer_pb2 as pb
from kalinka_server.renderer_ws_handler import PROTOCOL_VERSION

_HANDSHAKE_TIMEOUT_S = 30.0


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
        self._sources: dict[str, pb.Source] = {}
        self._current: Optional[str] = None
        self._queued: list[str] = []
        self._position_ms = 0
        # When the current source last started moving; None while it holds.
        self._moving_since: Optional[float] = None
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
        self._pump.join(timeout=10)
        self._link.close()

    def reconnect(self, *, restarted: bool = False) -> None:
        """Dial in again after :meth:`drop_link`: still playing, with the
        Hello naming the session kept, or ``restarted`` — a new instance with
        nothing playing and no session."""
        if restarted:
            self._instance_id = str(uuid.uuid4())
            self._session_id = None
            self._end_playback()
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
                    self._end_playback()
                elif payload == "command":
                    self._handle(env.command)
                elif payload == "goodbye":
                    return

    def _handle(self, command: pb.Command) -> None:
        op = command.WhichOneof("op")
        if op in ("set_source", "enqueue_source"):
            source = getattr(command, op).source
            self.sources.put(source)
            self._sources[source.source_token] = source
            if op == "set_source":
                self._queued.clear()
                self._start(source.source_token)
            else:
                self._enqueue(source.source_token)
        elif op == "remove_source":
            self._remove(command.remove_source.source_token)
        elif op == "clear_queue":
            self._finish(self._current)
        elif op == "pause":
            self._pause()
        elif op == "resume":
            self._resume()
        elif op == "seek":
            self._seek(command.seek.position_ms)
        elif op == "stop":
            had_current = self._current is not None
            self._end_playback()
            if had_current:
                self._report(pb.PLAYBACK_STATE_STOPPED)
        elif op == "request_snapshot":
            self._send(self._snapshot())

    def _enqueue(self, source_token: str) -> None:
        if self._current is None:
            self._start(source_token)
        else:
            self._queued.append(source_token)

    def _remove(self, source_token: str) -> None:
        if source_token != self._current:
            if source_token in self._queued:
                self._queued.remove(source_token)
            return
        if self._queued:
            self._start(self._queued.pop(0))
        else:
            self._finish(source_token)

    def _finish(self, source_token: Optional[str]) -> None:
        self._end_playback()
        if source_token is not None:
            self._report(pb.PLAYBACK_STATE_FINISHED, source_token)

    def _end_playback(self) -> None:
        self._current = None
        self._queued.clear()
        self._position_ms = 0
        self._moving_since = None

    def _start(self, source_token: str) -> None:
        previous, self._current = self._current, source_token
        self._position_ms = self._sources[source_token].start_offset_ms
        self._moving_since = None
        env = self._envelope()
        env.source_changed.source_token = source_token
        if previous is not None:
            env.source_changed.previous_source_token = previous
        env.source_changed.at_unix_ms = _now_ms()
        self._send(env)
        self._report(pb.PLAYBACK_STATE_PREPARING)
        self._moving_since = time.monotonic()
        self._report(pb.PLAYBACK_STATE_PLAYING)

    def _pause(self) -> None:
        if self._current is None or self._moving_since is None:
            return
        self._position_ms = self._position()
        self._moving_since = None
        self._report(pb.PLAYBACK_STATE_PAUSED)

    def _resume(self) -> None:
        if self._current is None or self._moving_since is not None:
            return
        self._moving_since = time.monotonic()
        self._report(pb.PLAYBACK_STATE_PLAYING)

    def _seek(self, position_ms: int) -> None:
        """The native pipeline re-buffers on a seek, then carries on as it was."""
        if self._current is None:
            return
        moving = self._moving_since is not None
        self._position_ms = position_ms
        self._moving_since = None
        self._report(pb.PLAYBACK_STATE_PREPARING)
        if moving:
            self._moving_since = time.monotonic()
            self._report(pb.PLAYBACK_STATE_PLAYING)
        else:
            self._report(pb.PLAYBACK_STATE_PAUSED)

    def _position(self) -> int:
        if self._moving_since is None:
            return self._position_ms
        return self._position_ms + int((time.monotonic() - self._moving_since) * 1000)

    def _state(self) -> int:
        if self._current is None:
            return pb.PLAYBACK_STATE_STOPPED
        if self._moving_since is None:
            return pb.PLAYBACK_STATE_PAUSED
        return pb.PLAYBACK_STATE_PLAYING

    def _report(self, state: int, source_token: Optional[str] = None) -> None:
        env = self._envelope()
        changed = env.playback_state_changed
        changed.state = state
        token = source_token or self._current
        if token is not None:
            changed.source_token = token
        changed.position_ms = self._position()
        changed.position_valid = state in (
            pb.PLAYBACK_STATE_PLAYING,
            pb.PLAYBACK_STATE_PAUSED,
        )
        changed.at_unix_ms = _now_ms()
        self._send(env)

    def _accept_session(self) -> None:
        env = self._envelope()
        env.session_open_result.session_id = self._session_id
        env.session_open_result.accepted = True
        self._send(env)
        self._send(self._snapshot())

    def _snapshot(self) -> pb.Envelope:
        env = self._envelope()
        snapshot = env.state_snapshot
        snapshot.playback_state = self._state()
        if self._current is not None:
            snapshot.current_source.CopyFrom(self._sources[self._current])
            snapshot.position_ms = self._position()
            snapshot.position_valid = True
        snapshot.queued_source_tokens.extend(self._queued)
        snapshot.captured_at_unix_ms = _now_ms()
        snapshot.volume.supported = False
        snapshot.volume.backend = pb.VOLUME_BACKEND_NONE
        return env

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


def _now_ms() -> int:
    return int(time.time() * 1000)
