"""Transcoder WebSocket endpoint: the renderer protocol's Envelopes and
handshake, then only its Transcode messages."""

from __future__ import annotations

import ipaddress
import logging

from fastapi import WebSocket, WebSocketDisconnect, status
from google.protobuf.message import DecodeError

from .config_model import KalinkaConfig
from .envelope_link import agreed_version
from .renderer_proto import renderer_pb2 as pb
from .renderer_ws_handler import local_machine_id
from .transcoders import TranscoderLink, TranscoderRecord, TranscoderRegistry

logger = logging.getLogger(__name__.split(".")[-1])

_NOT_A_TRANSCODERS = ("origin", "forwarded", "x-forwarded-for")


def _address(host: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return None
    mapped = ip.ipv4_mapped if ip.version == 6 else None
    return mapped or ip


def may_register(websocket: WebSocket) -> bool:
    """Whether the peer looks like a program on this machine.

    A transcoder is sent the accounts of the user's shares, so nothing else on
    the network may pose as one, and neither may a web page: a browser on this
    machine names the page in Origin, which the transcoder never sends. One
    behind a reverse proxy here only looks local, and not every proxy says it
    is one, so its Hello must name this machine too.
    """
    if any(name in websocket.headers for name in _NOT_A_TRANSCODERS):
        return False
    client = websocket.scope.get("client")
    server = websocket.scope.get("server")
    peer = _address(client[0] if client else None)
    if peer is None:
        return False
    return peer.is_loopback or peer == _address(server[0] if server else None)


async def handle_transcoder_connection(
    websocket: WebSocket, config: KalinkaConfig, registry: TranscoderRegistry
) -> None:
    if not may_register(websocket):
        logger.warning("Refusing a transcoder that is not on this machine")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await websocket.accept()
    link = TranscoderLink(websocket)
    transcoder_id: str | None = None
    try:
        while True:
            env = pb.Envelope()
            env.ParseFromString(await websocket.receive_bytes())
            payload = env.WhichOneof("payload")
            if payload == "hello":
                if transcoder_id is not None:
                    await link.send_goodbye(
                        pb.Goodbye.REASON_MALFORMED, "Hello already received"
                    )
                    return
                if not await _register(link, env.hello, config, registry):
                    return
                transcoder_id = env.hello.renderer_id
            elif payload == "transcode_open_result":
                registry.handle_open_result(
                    transcoder_id or "",
                    link,
                    env.in_reply_to,
                    env.transcode_open_result,
                )
            elif payload == "goodbye":
                return
            else:
                logger.debug("Ignoring transcoder message with payload %r", payload)
    except DecodeError:
        await link.send_goodbye(pb.Goodbye.REASON_MALFORMED, "unparseable envelope")
    except WebSocketDisconnect:
        pass
    finally:
        if transcoder_id is not None:
            registry.disconnect(transcoder_id, link)
        try:
            await websocket.close()
        except Exception:
            pass  # already closed by the other side


async def _register(
    link: TranscoderLink,
    hello: pb.Hello,
    config: KalinkaConfig,
    registry: TranscoderRegistry,
) -> bool:
    version = agreed_version(hello.protocol_versions)
    if version is None:
        logger.warning(
            "Transcoder '%s' speaks protocol %d-%d, which this server does not",
            hello.friendly_name,
            hello.protocol_versions.min,
            hello.protocol_versions.max,
        )
        await link.send_goodbye(
            pb.Goodbye.REASON_VERSION_UNSUPPORTED, "no protocol version in common"
        )
        return False
    if hello.platform.machine_id != local_machine_id():
        logger.warning("Refusing a transcoder that is not on this machine")
        await link.send_goodbye(
            pb.Goodbye.REASON_REJECTED, "not on the server's machine"
        )
        return False
    if not hello.renderer_id or not 0 < hello.transcoder.stream_port < 65536:
        await link.send_goodbye(
            pb.Goodbye.REASON_MALFORMED, "Hello describes no transcoder"
        )
        return False
    await link.send_welcome(config, version)
    await registry.register(
        TranscoderRecord(
            transcoder_id=hello.renderer_id,
            name=hello.friendly_name,
            software_version=hello.software_version,
            stream_port=hello.transcoder.stream_port,
            uri_schemes=tuple(hello.transcoder.uri_schemes),
            output_media_types=tuple(hello.transcoder.output_media_types),
            link=link,
        )
    )
    return True
