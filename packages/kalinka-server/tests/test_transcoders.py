"""A transcoder registers itself, and transcodes are opened on it by URL."""

import asyncio

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from kalinka_server import transcoder_ws_handler
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.envelope_link import PROTOCOL_VERSION
from kalinka_server.renderer_proto import renderer_pb2 as pb
from kalinka_server.transcoder_ws_handler import handle_transcoder_connection
from kalinka_server.transcoders import (
    SmbAccount,
    TranscodeOutput,
    TranscodeRefused,
    TranscoderRegistry,
    TranscoderUnavailable,
    TranscodeSource,
)

HOST = "192.0.2.10"
MACHINE_ID = "0123456789abcdef" * 2
SOURCE = TranscodeSource("file:///music/a.flac", "audio/flac")


class FakeTranscoder:
    """The other end of the socket: what it is told, and what it answers."""

    def __init__(self, client=("127.0.0.1", 5000), headers=None):
        self.scope = {"server": (HOST, 8000), "client": client}
        self.headers = headers or {}
        self.accepted = False
        self.closed = False
        self.received: list[pb.Envelope] = []
        self.accepts = True
        self.answers = True
        self._to_core: asyncio.Queue = asyncio.Queue()

    def say(self, env: pb.Envelope) -> None:
        self._to_core.put_nowait(env.SerializeToString())

    def say_bytes(self, data: bytes) -> None:
        self._to_core.put_nowait(data)

    def hang_up(self) -> None:
        self._to_core.put_nowait(None)

    def told(self, payload: str) -> list[pb.Envelope]:
        return [e for e in self.received if e.WhichOneof("payload") == payload]

    async def accept(self) -> None:
        self.accepted = True

    async def receive_bytes(self) -> bytes:
        data = await self._to_core.get()
        if data is None:
            raise WebSocketDisconnect(1000)
        return data

    async def send_bytes(self, data: bytes) -> None:
        if self.closed:
            raise RuntimeError("closed")
        env = pb.Envelope()
        env.ParseFromString(data)
        self.received.append(env)
        if env.WhichOneof("payload") == "transcode_open" and self.answers:
            reply = pb.Envelope()
            reply.in_reply_to = env.message_id
            result = reply.transcode_open_result
            result.accepted = self.accepts
            if self.accepts:
                result.stream_path = f"/stream/{env.transcode_open.transcode_id}"
            else:
                result.detail = "Unsupported source format"
            self.say(reply)

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        self.hang_up()


def hello(
    transcoder_id="t-1",
    port=9100,
    version=PROTOCOL_VERSION,
    machine_id=MACHINE_ID,
) -> pb.Envelope:
    env = pb.Envelope()
    env.hello.platform.machine_id = machine_id
    env.hello.protocol_versions.min = version
    env.hello.protocol_versions.max = version
    env.hello.renderer_id = transcoder_id
    env.hello.friendly_name = "Transcoder"
    env.hello.kind = pb.RENDERER_KIND_TRANSCODER
    env.hello.transcoder.stream_port = port
    env.hello.transcoder.uri_schemes.extend(["file", "smb"])
    env.hello.transcoder.output_media_types.append("audio/flac")
    return env


class Core:
    def __init__(self):
        self.registry = TranscoderRegistry(timeout_s=0.2)
        self.tasks: list[asyncio.Task] = []

    async def connect(self, peer: FakeTranscoder, *said: pb.Envelope) -> asyncio.Task:
        for env in said:
            peer.say(env)
        task = asyncio.create_task(
            handle_transcoder_connection(peer, KalinkaConfig(), self.registry)
        )
        self.tasks.append(task)
        for _ in range(20):
            await asyncio.sleep(0)
        return task


@pytest.fixture(autouse=True)
def machine_id(monkeypatch):
    monkeypatch.setattr(transcoder_ws_handler, "local_machine_id", lambda: MACHINE_ID)


@pytest.fixture
async def core():
    core = Core()
    yield core
    for task in core.tasks:
        task.cancel()
    await asyncio.gather(*core.tasks, return_exceptions=True)


async def test_a_transcoder_registers_and_is_welcomed(core):
    peer = FakeTranscoder()
    await core.connect(peer, hello())

    (record,) = core.registry.records
    assert (record.transcoder_id, record.stream_port) == ("t-1", 9100)
    (welcome,) = peer.told("welcome")
    assert welcome.welcome.protocol_version == PROTOCOL_VERSION


async def test_an_open_transcode_has_a_url_on_this_machine(core):
    peer = FakeTranscoder()
    await core.connect(peer, hello())
    source = TranscodeSource(
        "smb://nas/music/a b.flac",
        "audio/flac",
        start_offset_ms=1500,
        frame_range=(10, 20, 44100),
        account=SmbAccount("me", "secret", "HOME"),
    )

    opened = await core.registry.open(
        source, TranscodeOutput(sample_rate_hz=48000, channels=1)
    )

    assert opened.url == f"http://127.0.0.1:9100/stream/{opened.transcode_id}"
    assert len(opened.transcode_id) >= 16
    (sent,) = peer.told("transcode_open")
    request = sent.transcode_open
    assert request.source.uri == source.uri
    assert request.source.start_offset_ms == 1500
    assert request.source.frame_range.end_frame == 20
    assert (request.smb.username, request.smb.password) == ("me", "secret")
    assert request.output.sample_rate_hz == 48000
    assert request.output.bits_per_sample == 0


async def test_closing_tells_the_transcoder(core):
    peer = FakeTranscoder()
    await core.connect(peer, hello())
    opened = await core.registry.open(SOURCE, TranscodeOutput())

    await core.registry.close(opened)

    (closed,) = peer.told("transcode_close")
    assert closed.transcode_close.transcode_id == opened.transcode_id


async def test_a_refusal_says_why(core):
    peer = FakeTranscoder()
    peer.accepts = False
    await core.connect(peer, hello())

    with pytest.raises(TranscodeRefused, match="Unsupported source format"):
        await core.registry.open(SOURCE, TranscodeOutput())


async def test_nothing_is_opened_without_a_transcoder(core):
    with pytest.raises(TranscoderUnavailable):
        await core.registry.open(SOURCE, TranscodeOutput())


async def test_a_source_or_output_it_did_not_announce_is_refused(core):
    await core.connect(FakeTranscoder(), hello())

    with pytest.raises(TranscodeRefused):
        await core.registry.open(
            TranscodeSource("ftp://host/a.flac", "audio/flac"), TranscodeOutput()
        )
    with pytest.raises(TranscodeRefused):
        await core.registry.open(SOURCE, TranscodeOutput("audio/ogg"))


async def test_a_silent_transcoder_is_unavailable_and_told_to_drop_it(core):
    peer = FakeTranscoder()
    peer.answers = False
    await core.connect(peer, hello())

    with pytest.raises(TranscoderUnavailable):
        await core.registry.open(SOURCE, TranscodeOutput())

    assert len(peer.told("transcode_close")) == 1


async def test_a_lost_transcoder_fails_what_waits_on_it(core):
    peer = FakeTranscoder()
    peer.answers = False
    await core.connect(peer, hello())
    waiting = asyncio.create_task(core.registry.open(SOURCE, TranscodeOutput()))
    await asyncio.sleep(0)

    peer.hang_up()

    with pytest.raises(TranscoderUnavailable):
        await waiting
    assert core.registry.records == ()


async def test_a_caller_who_gives_up_leaves_nothing_open(core):
    peer = FakeTranscoder()
    peer.answers = False
    await core.connect(peer, hello())
    waiting = asyncio.create_task(core.registry.open(SOURCE, TranscodeOutput()))
    while not peer.told("transcode_open"):
        await asyncio.sleep(0)

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    (opened,) = peer.told("transcode_open")
    (closed,) = peer.told("transcode_close")
    assert closed.transcode_close.transcode_id == opened.transcode_open.transcode_id


@pytest.mark.parametrize("error", [RuntimeError("closed"), WebSocketDisconnect(1006)])
async def test_a_socket_closed_under_a_request_is_unavailable(core, error):
    peer = FakeTranscoder()
    await core.connect(peer, hello())

    async def broken(_):
        raise error

    peer.send_bytes = broken
    with pytest.raises(TranscoderUnavailable):
        await core.registry.open(SOURCE, TranscodeOutput())


async def test_a_newer_connection_replaces_the_older_one(core):
    older, newer = FakeTranscoder(), FakeTranscoder()
    old_task = await core.connect(older, hello(port=9100))
    await core.connect(newer, hello(port=9200))
    await old_task

    (goodbye,) = older.told("goodbye")
    assert goodbye.goodbye.reason == pb.Goodbye.REASON_REPLACED
    assert [r.stream_port for r in core.registry.records] == [9200]


@pytest.mark.parametrize(
    "said, reason",
    [
        ([hello(version=99)], pb.Goodbye.REASON_VERSION_UNSUPPORTED),
        ([hello(port=0)], pb.Goodbye.REASON_MALFORMED),
        ([hello(machine_id="f" * 32)], pb.Goodbye.REASON_REJECTED),
        ([hello(machine_id="")], pb.Goodbye.REASON_REJECTED),
        ([hello(), hello()], pb.Goodbye.REASON_MALFORMED),
    ],
)
async def test_a_handshake_that_makes_no_sense_ends_the_link(core, said, reason):
    peer = FakeTranscoder()
    task = await core.connect(peer, *said)
    await task

    (goodbye,) = peer.told("goodbye")
    assert goodbye.goodbye.reason == reason
    assert core.registry.records == ()


async def test_bytes_that_are_no_envelope_end_the_link(core):
    peer = FakeTranscoder()
    peer.say_bytes(b"\xff\xff\xff")
    task = await core.connect(peer)
    await task

    assert peer.told("goodbye")


@pytest.mark.parametrize(
    "peer, allowed",
    [
        (dict(client=("127.0.0.1", 1)), True),
        (dict(client=("::1", 1)), True),
        (dict(client=("::ffff:127.0.0.1", 1)), True),
        (dict(client=(HOST, 1)), True),
        (dict(client=("192.0.2.20", 1)), False),
        (dict(client=None), False),
        (dict(headers={"origin": "http://evil.example"}), False),
        (dict(headers={"x-forwarded-for": "203.0.113.9"}), False),
    ],
)
async def test_only_a_program_on_this_machine_may_register(core, peer, allowed):
    fake = FakeTranscoder(**peer)
    await core.connect(fake, hello())

    assert fake.accepted is allowed
    assert bool(core.registry.records) is allowed


def test_credentials_and_urls_stay_out_of_reprs():
    account = SmbAccount("me", "hunter2")
    source = TranscodeSource("https://h/a?key=hunter2", "audio/flac", account=account)

    assert "hunter2" not in repr(source)


def test_a_web_page_is_turned_away_at_the_handshake():
    app = FastAPI()
    registry = TranscoderRegistry()

    @app.websocket("/transcoder/ws")
    async def endpoint(websocket: WebSocket):
        await handle_transcoder_connection(websocket, KalinkaConfig(), registry)

    client = TestClient(app, client=("127.0.0.1", 1))
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/transcoder/ws", headers={"origin": "http://evil.example"}
        ):
            pass
    with client.websocket_connect("/transcoder/ws") as socket:
        socket.send_bytes(hello().SerializeToString())
        env = pb.Envelope()
        env.ParseFromString(socket.receive_bytes())
        assert env.WhichOneof("payload") == "welcome"
