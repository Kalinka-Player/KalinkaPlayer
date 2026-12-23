"""The Core's send side of one connection carrying protobuf Envelopes."""

from __future__ import annotations

import asyncio
import time

from fastapi import WebSocket

from .config_model import KalinkaConfig
from .renderer_proto import renderer_pb2 as pb
from .server_identity import get_server_id
from .version import get_rest_api_version, get_version

# Protocol versions this Core speaks; independent of REST_API_VERSION.
MIN_PROTOCOL_VERSION = 2
PROTOCOL_VERSION = 3


def agreed_version(versions: pb.ProtocolVersionRange) -> int | None:
    """The newest protocol version both sides speak; None when there is none."""
    version = min(versions.max, PROTOCOL_VERSION)
    return version if max(versions.min, MIN_PROTOCOL_VERSION) <= version else None


class EnvelopeLink:
    """Numbers and sends Envelopes, one at a time, and holds the handshake's
    replies, which every kind of peer gets alike."""

    def __init__(self, websocket: WebSocket):
        self._websocket = websocket
        self._out_id = 0
        self._send_lock = asyncio.Lock()

    def next_message_id(self) -> int:
        self._out_id += 1
        return self._out_id

    def _envelope(self, message_id: int | None = None) -> pb.Envelope:
        env = pb.Envelope()
        env.message_id = (
            message_id if message_id is not None else self.next_message_id()
        )
        return env

    async def _send(self, env: pb.Envelope) -> None:
        async with self._send_lock:
            await self._websocket.send_bytes(env.SerializeToString())

    async def send_welcome(self, config: KalinkaConfig, version: int) -> None:
        env = self._envelope()
        welcome = env.welcome
        welcome.protocol_version = version
        welcome.server_id = get_server_id()
        welcome.server_name = config.server.service_name
        welcome.server_version = get_version()
        welcome.api_version = get_rest_api_version()
        welcome.server_time_unix_ms = int(time.time() * 1000)
        await self._send(env)

    async def send_goodbye(self, reason, detail: str) -> None:
        env = self._envelope()
        env.goodbye.reason = reason
        env.goodbye.detail = detail
        await self._send(env)

    async def replace(self) -> None:
        """Retire this session in favour of a newer connection."""
        try:
            await self.send_goodbye(
                pb.Goodbye.REASON_REPLACED,
                "another connection registered this renderer_id",
            )
            await self._websocket.close()
        except Exception:
            pass  # the old link may already be dead
