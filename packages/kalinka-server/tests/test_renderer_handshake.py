"""A renderer whose protocol the Core does not speak must stay reachable.

Hanging up on it would make it invisible to every client, leaving a shell on
its own machine as the only way to upgrade it — which is precisely the case
this handshake exists to survive.
"""

import asyncio
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from fastapi import WebSocketDisconnect
from kalinka_plugin_sdk.direct_playback import OutputCapabilities
from kalinka_plugin_sdk.events import RendererOutputDevice

from kalinka_server.config_model import KalinkaConfig
from kalinka_server.media_formats import MediaFormat, PlayableFormats
from kalinka_server.renderer_capabilities import (
    DspCapabilities,
    RendererCapabilities,
)
from kalinka_server.renderer_config import RendererConfigService
from kalinka_server.renderer_proto import renderer_pb2 as pb
from kalinka_server.renderer_registry import RendererRegistry
from kalinka_server.renderer_sessions import SessionPool
from kalinka_server.renderer_upgrade import RendererUpgradeService
from kalinka_server.renderer_ws_handler import (
    PROTOCOL_VERSION,
    RendererSession,
    handle_renderer_connection,
    runs_here,
)

SERVER_ADDR = ("192.168.50.85", 8000)


class FakeWebSocket:
    """Feeds queued frames to the handler and records what it sends back."""

    def __init__(self, incoming: list[pb.Envelope], client=("192.168.50.20", 51234)):
        self._incoming = list(incoming)
        self.sent: list[pb.Envelope] = []
        self.scope = {"server": SERVER_ADDR, "client": client}
        self.accepted = False
        self.closed = False

    async def accept(self) -> None:
        self.accepted = True

    async def receive_bytes(self) -> bytes:
        if not self._incoming:
            raise WebSocketDisconnect(1000)
        return self._incoming.pop(0).SerializeToString()

    async def send_bytes(self, data: bytes) -> None:
        env = pb.Envelope()
        env.ParseFromString(data)
        self.sent.append(env)

    async def close(self) -> None:
        self.closed = True


def _hello(
    min_version: int = PROTOCOL_VERSION,
    max_version: int = PROTOCOL_VERSION,
    hostname: str = "attic",
) -> pb.Envelope:
    env = pb.Envelope()
    hello = env.hello
    hello.protocol_versions.min = min_version
    hello.protocol_versions.max = max_version
    hello.renderer_id = "old-rid"
    hello.instance_id = "inst-1"
    hello.friendly_name = "Old Renderer"
    hello.software_version = "0.3.0"
    hello.kind = pb.RENDERER_KIND_NATIVE
    hello.platform.os = "linux"
    hello.platform.hostname = hostname
    return env


def _volume_report() -> pb.Envelope:
    """Any message that only means something under an agreed protocol."""
    env = pb.Envelope()
    env.volume_changed.volume.current = 40
    return env


async def _run(
    incoming: list[pb.Envelope], pool=None, on_ready=None, websocket=None, **connection
) -> tuple[FakeWebSocket, RendererRegistry]:
    registry = RendererRegistry(offline_timeout_s=30.0)
    if pool is None:
        pool = SessionPool(registry, "test-server-id")
    registry.set_on_removed(pool.handle_renderer_removed)
    websocket = websocket or FakeWebSocket(incoming, **connection)

    async def no_playback(_renderer_id: str) -> None:
        pass

    await asyncio.wait_for(
        handle_renderer_connection(
            websocket,
            KalinkaConfig(),
            registry,
            pool,
            RendererConfigService(registry),
            RendererUpgradeService(registry, lambda _: False, no_playback),
            on_ready=on_ready,
        ),
        timeout=5,
    )
    return websocket, registry


async def test_incompatible_renderer_registers_and_is_told_our_version():
    websocket, registry = await _run(
        [_hello(PROTOCOL_VERSION + 5, PROTOCOL_VERSION + 6)]
    )

    (entry,) = registry.list()
    assert entry["renderer_id"] == "old-rid"
    assert entry["compatible"] is False
    assert entry["software_version"] == "0.3.0"

    # The Welcome is what names the version it has to become; a Goodbye would
    # have ended the only conversation available with it.
    welcomes = [e for e in websocket.sent if e.WhichOneof("payload") == "welcome"]
    assert [w.welcome.protocol_version for w in welcomes] == [PROTOCOL_VERSION]
    assert not [e for e in websocket.sent if e.WhichOneof("payload") == "goodbye"]


async def test_a_compatible_renderer_still_registers_as_compatible():
    _, registry = await _run([_hello(PROTOCOL_VERSION, PROTOCOL_VERSION)])
    (entry,) = registry.list()
    assert entry["compatible"] is True


async def test_messages_from_an_incompatible_renderer_are_not_acted_on():
    """Their meaning is not agreed, so they are dropped rather than believed."""
    pool = create_autospec(SessionPool, instance=True)
    await _run(
        [_hello(PROTOCOL_VERSION + 5, PROTOCOL_VERSION + 6), _volume_report()],
        pool=pool,
    )
    pool.reconcile.assert_not_called()
    pool.handle_state.assert_not_called()


async def test_a_compatible_renderer_is_reconciled_and_its_state_believed():
    """The control: the same two messages do reach the pool when the protocol
    is agreed, so the test above is measuring the version gate."""
    pool = create_autospec(SessionPool, instance=True)
    await _run(
        [_hello(PROTOCOL_VERSION, PROTOCOL_VERSION), _volume_report()], pool=pool
    )
    pool.reconcile.assert_awaited_once()
    pool.handle_state.assert_called_once()


async def test_a_compatible_renderer_is_ready_once_it_has_been_welcomed():
    """Before its Welcome a renderer drops settings requests unanswered."""
    ready = []
    websocket = FakeWebSocket([_hello()])

    def on_ready(renderer_id):
        sent = [e.WhichOneof("payload") for e in websocket.sent]
        ready.append((renderer_id, sent))

    await _run([], on_ready=on_ready, websocket=websocket)
    assert ready == [("old-rid", ["welcome"])]


async def test_an_incompatible_renderer_is_never_ready():
    ready = []
    await _run(
        [_hello(PROTOCOL_VERSION + 5, PROTOCOL_VERSION + 6)], on_ready=ready.append
    )
    assert ready == []


MACHINE_ID = "1234567890abcdef1234567890abcdef"


@pytest.mark.parametrize(
    "client", [("127.0.0.1", 40000), ("::1", 40000), (SERVER_ADDR[0], 40000)]
)
@pytest.mark.parametrize("hostname", ["kalinka", "kalinka.local", "renamed-host"])
async def test_machine_identity_recognises_local_renderer(
    monkeypatch, client, hostname
):
    monkeypatch.setattr(Path, "read_text", lambda _: MACHINE_ID + "\n")
    hello = _hello(hostname=hostname)
    hello.hello.platform.machine_id = MACHINE_ID
    _, registry = await _run([hello], client=client)
    assert registry.list()[0]["local"] is True


@pytest.mark.parametrize("machine_id", ["", "f" * 32, "0" * 32, "uninitialized", "bad"])
async def test_a_proxy_or_shared_hostname_does_not_prove_locality(
    monkeypatch, machine_id
):
    monkeypatch.setattr(Path, "read_text", lambda _: MACHINE_ID)
    hello = _hello(hostname="kalinka")
    hello.hello.platform.machine_id = machine_id
    _, registry = await _run([hello], client=(SERVER_ADDR[0], 40000))
    assert registry.list()[0]["local"] is False


async def test_an_incompatible_local_renderer_is_recognised(monkeypatch):
    monkeypatch.setattr(Path, "read_text", lambda _: MACHINE_ID)
    hello = _hello(PROTOCOL_VERSION + 5, PROTOCOL_VERSION + 6)
    hello.hello.platform.machine_id = MACHINE_ID
    _, registry = await _run([hello])
    assert registry.list()[0]["local"] is True


@pytest.mark.parametrize(
    "client, address",
    [
        (("192.168.50.20", 51234), "192.168.50.20"),
        (("::ffff:192.168.50.21", 51234), "192.168.50.21"),
        (("127.0.0.1", 40000), None),
        (("::1", 40000), None),
        (("fe80::1", 40000), None),
        (None, None),
    ],
)
async def test_the_renderer_is_listed_at_the_address_it_connected_from(
    client, address
):
    _, registry = await _run([_hello()], client=client)
    assert registry.list()[0]["address"] == address


def test_missing_machine_identity_is_not_local(monkeypatch):
    def missing(_):
        raise FileNotFoundError

    monkeypatch.setattr(Path, "read_text", missing)
    assert not runs_here(MACHINE_ID)


def _capabilities_changed(dsd: bool) -> pb.Envelope:
    env = pb.Envelope()
    env.capabilities_changed.capabilities.dsd = dsd
    return env


async def test_what_hello_says_the_renderer_plays_is_kept():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.dsd = True
    _, registry = await _run([hello])
    assert registry.get("old-rid").capabilities == RendererCapabilities(
        output=OutputCapabilities(dsd=True)
    )


async def test_what_hello_says_the_dsp_can_do_is_kept():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    dsp = hello.hello.capabilities.dsp
    dsp.dsd_to_pcm = True
    dsp.steps.extend(["dsd_to_pcm", "dsd_gain", "dither"])
    dsp.max_output_channels = 2
    _, registry = await _run([hello])
    assert registry.get("old-rid").capabilities.dsp == DspCapabilities(
        dsd_to_pcm=True,
        steps=("dsd_to_pcm", "dsd_gain", "dither"),
        max_output_channels=2,
    )


async def test_the_dsd_a_renderer_plays_as_dsd_is_kept_and_so_is_none_of_it():
    for rates in ((2822400, 5644800), ()):
        hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
        hello.hello.capabilities.dsd_output.SetInParent()
        hello.hello.capabilities.dsd_output.rates_hz.extend(rates)
        _, registry = await _run([hello])
        assert registry.get("old-rid").capabilities.dsd_rates == rates


async def test_the_containers_hello_says_the_renderer_decodes_are_kept():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.formats.add(media_type="audio/flac")
    hello.hello.capabilities.formats.add(
        media_type="audio/mp4", codecs=["aac", "flac"]
    )
    _, registry = await _run([hello])
    assert registry.get("old-rid").capabilities.formats == PlayableFormats(
        (
            MediaFormat("audio/flac"),
            MediaFormat("audio/mp4", ("aac", "flac")),
        )
    )


async def test_a_renderer_that_lists_no_containers_has_none_listed():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.dsd = True
    _, registry = await _run([hello])
    assert not registry.get("old-rid").capabilities.formats.listed


async def test_a_renderer_too_old_to_describe_its_dsp_is_not_guessed_at():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.dsd = True
    _, registry = await _run([hello])
    assert registry.get("old-rid").capabilities.dsp is None


async def test_a_renderer_too_old_to_say_what_it_plays_is_not_guessed_at():
    _, registry = await _run([_hello(PROTOCOL_VERSION, PROTOCOL_VERSION)])
    assert registry.get("old-rid").capabilities is None


async def test_a_change_in_what_the_renderer_plays_is_believed():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.dsd = False
    _, registry = await _run([hello, _capabilities_changed(True)])
    assert registry.get("old-rid").capabilities == RendererCapabilities(
        output=OutputCapabilities(dsd=True)
    )


async def test_a_restatement_replaces_what_the_dsp_was_said_to_do():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.dsp.dsd_to_pcm = True
    changed = pb.Envelope()
    changed.capabilities_changed.capabilities.dsp.max_output_channels = 2
    _, registry = await _run([hello, changed])
    assert registry.get("old-rid").capabilities.dsp == DspCapabilities(
        max_output_channels=2
    )


async def test_an_incompatible_renderer_is_not_believed_about_what_it_plays():
    hello = _hello(PROTOCOL_VERSION + 5, PROTOCOL_VERSION + 6)
    hello.hello.capabilities.dsd = True
    _, registry = await _run([hello, _capabilities_changed(True)])
    assert registry.get("old-rid").capabilities is None


async def test_the_sound_card_hello_names_is_kept():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    card = hello.hello.capabilities.output_device
    card.card_id = "AUDIO"
    card.name = "SMSL USB AUDIO"
    card.present = True
    _, registry = await _run([hello])
    assert registry.get("old-rid").capabilities.output_device == RendererOutputDevice(
        card_id="AUDIO", name="SMSL USB AUDIO", present=True
    )


async def test_the_rates_hello_names_are_kept():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.output_rates_hz.append(48000)
    hello.hello.capabilities.accepted_rates_hz.extend([44100, 48000])
    _, registry = await _run([hello])
    capabilities = registry.get("old-rid").capabilities
    assert capabilities.output_rates == (48000,)
    assert capabilities.accepted_rates == (44100, 48000)


async def test_a_renderer_naming_no_sound_card_has_none():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.dsd = True
    _, registry = await _run([hello])
    assert registry.get("old-rid").capabilities.output_device is None


async def test_a_sound_card_gone_is_believed():
    hello = _hello(PROTOCOL_VERSION, PROTOCOL_VERSION)
    hello.hello.capabilities.output_device.card_id = "AUDIO"
    hello.hello.capabilities.output_device.present = True
    gone = pb.Envelope()
    gone.capabilities_changed.capabilities.output_device.card_id = "AUDIO"
    _, registry = await _run([hello, gone])
    card = registry.get("old-rid").descriptor().output_device
    assert card == RendererOutputDevice(card_id="AUDIO", present=False)


async def test_playback_events_reach_the_session_they_name():
    pool = create_autospec(SessionPool, instance=True)
    event = pb.Envelope()
    event.session_id = "session-1"
    event.playback_event.source_token = "7"
    event.playback_event.clipping.clipped_samples = 3

    await _run([_hello(), event], pool=pool)

    pool.handle_playback_event.assert_called_once_with(
        "old-rid", session_id="session-1", message=event.playback_event
    )


async def test_older_renderer_negotiates_v2():
    ws, registry = await _run([_hello(2, 2)])
    assert registry.get("old-rid").compatible
    assert [e.welcome.protocol_version for e in ws.sent if e.HasField("welcome")] == [2]


async def test_profile_selection_uses_the_core_address_of_the_connection():
    ws = FakeWebSocket([])
    ws.scope["server"] = ("2001:db8::4", 8000)
    session = RendererSession(ws)
    digest = "ef" * 32
    await session.send_config_update(7, {"dsp.profile": digest})
    await session.send_config_update(8, {"dsp.profile": "none"})
    selection, clear = ws.sent
    assert selection.message_id == 7
    assert selection.config_update.dsp_profile_url == (
        f"http://[2001:db8::4]:8000/dsp/profiles/{digest}"
    )
    assert clear.config_update.dsp_profile_url == ""


async def test_room_history_is_negotiated_with_the_music_reader():
    hello = _hello()
    hello.hello.capabilities.music_pcm = 1
    hello.hello.capabilities.music_history_by_rate.update(
        {96000: 12800, 48000: 6400, 1: 32, 44100: 1 << 31}
    )
    _, registry = await _run([hello])
    capabilities = registry.get("old-rid").capabilities
    assert capabilities.music_pcm == 1
    assert capabilities.music_history_by_rate == ((48000, 6400), (96000, 12800))
