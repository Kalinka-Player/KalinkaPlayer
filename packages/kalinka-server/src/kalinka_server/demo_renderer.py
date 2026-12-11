"""An output that plays nothing, in time.

A demo server has no sound card and no renderer process, yet the queue, the
progress bar and track changes must behave as they do at home. This renderer
lives in the server and is reached through the same registry and session pool
a connected one is: it fetches no audio, and its clock is the wall clock, so a
track ends when its length says it should.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from .renderer_config import RendererConfigService
from .renderer_proto import renderer_pb2 as pb
from .renderer_registry import RendererRegistry
from .renderer_sessions import SessionPool
from .renderer_state import StateChange
from .simulated_player import Clock, SimulatedPlayer
from .version import get_version

RENDERER_ID = "demo-output"
_NAME = "Demo output"
_NO_SETTINGS = "The demo output has no settings"
_MAX_VOLUME = 100


class DemoRenderer:
    """A renderer that keeps time without making a sound: a SimulatedPlayer
    reached through the registry and session pool, with a volume that is only
    remembered and echoed, and no settings.

    Implements the RendererLink the pool and the config service drive. Every
    call arrives on the server's event loop, and every timer fires there.

    @param duration_ms_of How long the source a token names runs, or None when
        nobody knows. Asked once, when the source is enqueued.
    @param clock A LoopClock unless a test steps time by hand.
    """

    def __init__(
        self,
        registry: RendererRegistry,
        pool: SessionPool,
        configs: RendererConfigService,
        duration_ms_of: Callable[[str], int | None],
        clock: Clock | None = None,
    ):
        self._registry = registry
        self._pool = pool
        self._configs = configs
        self._player = SimulatedPlayer(self._send, duration_ms_of, clock)
        self._instance_id = uuid.uuid4().hex
        self._message_id = 0
        self._session_id: str | None = None
        self._volume = 40

    def connect(self) -> None:
        """Register with the registry, as a renderer's Hello does."""
        self._registry.register(
            renderer_id=RENDERER_ID,
            instance_id=self._instance_id,
            friendly_name=_NAME,
            software_version=get_version(),
            kind="native",
            platform={"os": "simulated"},
            session=self,
            compatible=True,
            upgrade_supported=False,
        )

    async def shutdown(self) -> None:
        self._player.reset()

    def next_message_id(self) -> int:
        self._message_id += 1
        return self._message_id

    async def send_session_open(
        self, session_id: str, force_fixed_output: bool = False
    ) -> None:
        self._player.reset()
        self._session_id = session_id
        self._pool.handle_open_result(
            RENDERER_ID,
            session_id=session_id,
            accepted=True,
            busy=False,
            detail="",
            owner_server_id="",
        )
        self._send(StateChange.SNAPSHOT, self._snapshot())

    async def send_session_close(self, session_id: str, reason: Any) -> None:
        if session_id == self._session_id:
            self._player.reset()
            self._session_id = None

    async def send_command(self, session_id: str, command: pb.Command) -> None:
        if session_id != self._session_id:
            return
        op = command.WhichOneof("op")
        if op == "set_volume":
            self._volume = min(command.set_volume.percent, _MAX_VOLUME)
            changed = pb.VolumeChanged()
            self._fill_volume(changed.volume)
            self._send(StateChange.VOLUME, changed)
        elif op == "request_snapshot":
            self._send(StateChange.SNAPSHOT, self._snapshot())
        else:
            self._player.apply(command)

    async def send_config_request(self, message_id: int) -> None:
        self._configs.handle_reply(
            RENDERER_ID, self, message_id, pb.ConfigSnapshot(config_version="demo")
        )

    async def send_config_update(
        self, message_id: int, changes: dict[str, str]
    ) -> None:
        result = pb.ConfigResult(config_version="demo")
        for path in changes:
            result.outcomes.add(path=path, applied=False, error=_NO_SETTINGS)
        self._configs.handle_reply(RENDERER_ID, self, message_id, result)

    async def send_upgrade(self, message_id: int, target_version: str) -> None:
        pass

    async def replace(self) -> None:
        pass

    def _snapshot(self) -> pb.StateSnapshot:
        snapshot = self._player.snapshot()
        self._fill_volume(snapshot.volume)
        return snapshot

    def _fill_volume(self, out: pb.VolumeState) -> None:
        out.supported = True
        out.current = self._volume
        out.max = _MAX_VOLUME
        out.backend = pb.VOLUME_BACKEND_SOFTWARE

    def _send(self, change: StateChange, message: Any) -> None:
        if self._session_id is None:
            return
        self._pool.handle_state(
            RENDERER_ID, session_id=self._session_id, change=change, message=message
        )
