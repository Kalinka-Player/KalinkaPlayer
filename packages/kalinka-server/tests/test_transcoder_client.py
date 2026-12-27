"""Streams are opened on the transcoder, which only ever listens."""

import asyncio
import logging

import pytest
from websockets.asyncio.server import unix_serve

from kalinka_plugin_sdk.transcoder import (
    DsdToPcm,
    SmbAccount,
    TranscodeOutput,
    TranscodeRefused,
    TranscoderUnavailable,
    TranscodeSource,
)
from kalinka_server.transcoder_client import (
    TranscodedStream,
    TranscoderClient,
    default_socket_path,
)
from kalinka_server.transcoder_proto import transcoder_pb2 as pb

SOURCE = TranscodeSource("file:///music/a.flac", "audio/flac")


def ready() -> pb.Envelope:
    env = pb.Envelope()
    env.ready.protocol = 2
    env.ready.audio_port = 8010
    return env


def accepted(stream_id: str) -> pb.Envelope:
    env = pb.Envelope()
    env.accepted.stream_id = stream_id
    env.accepted.path = f"/stream/{stream_id}"
    return env


def opened(stream_id: str) -> pb.Envelope:
    env = pb.Envelope()
    env.opened.stream_id = stream_id
    env.opened.media_type = "audio/flac"
    env.opened.source_format.sample_rate_hz = 96000
    env.opened.output_format.sample_rate_hz = 48000
    env.opened.duration_ms = 1234
    env.opened.last_start_offset_ms = 1200
    env.opened.signal_path.steps.add(kind="resample", name="Resampling")
    return env


class FakeTranscoder:
    """The other end of the socket: what it is told, and what it answers."""

    def __init__(self):
        self.told: list[pb.Envelope] = []
        self.paths: list[str] = []
        self.sockets: list = []
        self.heard = asyncio.Event()
        self.answer = lambda env: opened(env.open.stream_id)
        self.greeting = ready().SerializeToString()
        self.takes_in = True

    async def handle(self, socket) -> None:
        self.paths.append(socket.request.path)
        self.sockets.append(socket)
        await socket.send(self.greeting)
        async for data in socket:
            env = pb.Envelope.FromString(data)
            self.told.append(env)
            self.heard.set()
            if env.WhichOneof("payload") != "open":
                continue
            if self.takes_in:
                await socket.send(accepted(env.open.stream_id).SerializeToString())
            answer = self.answer(env)
            if answer is not None:
                await socket.send(answer.SerializeToString())

    async def told_to_close(self) -> str:
        """The stream it is told to close, once it is."""
        async with asyncio.timeout(5):
            while self.told[-1].WhichOneof("payload") != "close":
                self.heard.clear()
                await self.heard.wait()
        return self.told[-1].close.stream_id


@pytest.fixture
def socket_path(tmp_path):
    return tmp_path / "control.sock"


@pytest.fixture
async def transcoder(socket_path):
    fake = FakeTranscoder()
    async with unix_serve(fake.handle, str(socket_path)):
        yield fake


@pytest.fixture
async def client(transcoder, socket_path):
    client = TranscoderClient(socket_path, open_timeout_s=0.3)
    yield client
    await client.shutdown()


async def until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def test_passthrough_sends_no_conversion_or_playback_request(client, transcoder):
    source = TranscodeSource("smb://nas/music/album.dsf", "audio/dsd")
    stream = await (await client.begin(source, None)).opened()
    request = transcoder.told[0].open
    assert request.smb_passthrough
    assert request.source.uri == source.uri
    assert request.source.mime_type == "audio/dsd"
    assert not request.HasField("output") and not request.HasField("playback")
    await stream.aclose()
    assert await transcoder.told_to_close() == request.stream_id


async def test_an_open_track_comes_back_as_a_stream(client, transcoder):
    source = TranscodeSource(
        "smb://nas/music/a b.flac",
        "audio/flac",
        start_offset_ms=1500,
        length_ms=10_000,
        approximate_start=True,
        frame_range=(10, 20, 44100),
        account=SmbAccount("me", "secret", "HOME"),
    )

    stream = await client.open(
        source,
        TranscodeOutput(
            sample_rate_hz=48000,
            dsd=DsdToPcm("2x", "50k", "6"),
            max_sample_rate_hz=96000,
        ),
    )

    assert stream.url == f"http://127.0.0.1:8010/stream/{stream.stream_id}"
    assert stream.duration_ms == 1234
    assert stream.last_start_offset_ms == 1200
    assert stream.source_format.sample_rate == 96000
    assert stream.output_format.sample_rate == 48000
    assert [step.kind for step in stream.signal_path.steps] == ["resample"]
    assert transcoder.paths == ["/v1"]
    request = transcoder.told[0].open
    assert len(request.stream_id) >= 16
    assert request.source.uri == source.uri
    assert request.source.start_offset_ms == 1500
    assert request.source.length_ms == 10_000
    assert request.source.approximate_start
    assert request.source.frame_range.end_frame == 20
    assert request.source.smb.password == "secret"
    assert request.output.sample_rate_hz == 48000
    assert request.output.max_sample_rate_hz == 96000
    assert request.output.bits_per_sample == 0
    dsd = request.output.dsd
    assert (dsd.pcm_rate, dsd.filter, dsd.gain) == ("2x", "50k", "6")


async def test_streams_share_a_connection_and_are_answered_in_any_order(
    client, transcoder
):
    transcoder.answer = lambda env: None
    both = [asyncio.create_task(client.open(SOURCE)) for _ in range(2)]
    async with asyncio.timeout(5):
        while len(transcoder.told) < 2:
            await asyncio.sleep(0)
    ids = [env.open.stream_id for env in transcoder.told]
    for stream_id in reversed(ids):
        await transcoder.sockets[0].send(opened(stream_id).SerializeToString())

    streams = await asyncio.gather(*both)

    assert {s.stream_id for s in streams} == set(ids)
    assert len(transcoder.sockets) == 1


async def test_closing_tells_the_transcoder(client, transcoder):
    stream = await client.open(SOURCE)
    await stream.aclose()
    assert await transcoder.told_to_close() == stream.stream_id


async def test_a_refusal_says_why(client, transcoder):
    def refuse(env):
        reply = pb.Envelope()
        reply.refused.stream_id = env.open.stream_id
        reply.refused.reason = pb.Refused.REASON_UNREADABLE
        reply.refused.detail = "No such file"
        return reply

    transcoder.answer = refuse
    with pytest.raises(TranscodeRefused, match="No such file") as refused:
        await client.open(SOURCE)
    assert refused.value.reason == "unreadable"


async def test_a_track_can_be_read_before_it_is_open(client, transcoder):
    transcoder.answer = lambda env: None
    opening = await client.begin(SOURCE)
    stream_id = transcoder.told[0].open.stream_id
    assert (opening.port, opening.path) == (8010, f"/stream/{stream_id}")

    waiting = asyncio.create_task(opening.opened())
    await transcoder.sockets[0].send(opened(stream_id).SerializeToString())
    assert (await waiting).duration_ms == 1234


async def test_a_track_opened_before_anyone_asks_is_not_missed(client, transcoder):
    opening = await client.begin(SOURCE)
    await asyncio.sleep(0.05)
    assert (await opening.opened()).duration_ms == 1234


async def test_a_track_not_taken_in_is_refused_at_once(client, transcoder):
    def refuse(env):
        reply = pb.Envelope()
        reply.refused.stream_id = env.open.stream_id
        reply.refused.reason = pb.Refused.REASON_BUSY
        return reply

    transcoder.takes_in = False
    transcoder.answer = refuse
    with pytest.raises(TranscodeRefused) as refused:
        await client.begin(SOURCE)
    assert refused.value.reason == "busy"


async def test_no_transcoder_is_an_error_of_its_own(socket_path):
    with pytest.raises(TranscoderUnavailable):
        await TranscoderClient(socket_path).open(SOURCE)


@pytest.mark.parametrize("greeting", [b"\xff\xff", "text", b""])
async def test_one_that_does_not_greet_is_no_transcoder(client, transcoder, greeting):
    transcoder.greeting = greeting
    with pytest.raises(TranscoderUnavailable):
        await client.open(SOURCE)
    assert not client.available


async def test_incompatible_service_is_diagnosed(client, transcoder, caplog):
    incompatible = ready()
    incompatible.ready.protocol = 1
    transcoder.greeting = incompatible.SerializeToString()
    with pytest.raises(TranscoderUnavailable, match="Unsupported transcoder protocol"):
        await client.open(SOURCE)
    assert not client.available
    assert "matching server bundle" in caplog.text


def test_the_socket_is_looked_for_under_the_prefix(monkeypatch):
    monkeypatch.setenv("KALINKA_PREFIX", "/srv/k")
    path = str(default_socket_path())
    assert path == "/srv/k/run/kalinka-transcoder/control.sock"


async def test_a_silent_transcoder_is_unavailable_and_told_to_drop_it(
    client, transcoder
):
    transcoder.answer = lambda env: None
    with pytest.raises(TranscoderUnavailable):
        await client.open(SOURCE)
    assert await transcoder.told_to_close() == transcoder.told[0].open.stream_id


async def test_one_that_does_not_take_a_track_in_is_not_waited_for(
    transcoder, socket_path
):
    client = TranscoderClient(socket_path, accept_timeout_s=0.05, open_timeout_s=60)
    transcoder.takes_in = False
    transcoder.answer = lambda env: None
    try:
        async with asyncio.timeout(5):
            with pytest.raises(TranscoderUnavailable):
                await client.begin(SOURCE)
    finally:
        await client.shutdown()


async def test_a_caller_who_gives_up_leaves_nothing_open(client, transcoder):
    transcoder.answer = lambda env: None
    waiting = asyncio.create_task(client.open(SOURCE))
    await asyncio.wait_for(transcoder.heard.wait(), 5)

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert await transcoder.told_to_close() == transcoder.told[0].open.stream_id


async def test_a_lost_transcoder_fails_what_waits_and_is_found_again(
    client, transcoder
):
    transcoder.answer = lambda env: None
    waiting = asyncio.create_task(client.open(SOURCE))
    await asyncio.wait_for(transcoder.heard.wait(), 5)
    await transcoder.sockets[0].close()
    with pytest.raises(TranscoderUnavailable):
        await waiting

    transcoder.answer = lambda env: opened(env.open.stream_id)
    assert (await client.open(SOURCE)).media_type == "audio/flac"
    assert len(transcoder.sockets) == 2


async def test_closing_a_stream_of_a_lost_connection_is_harmless(client, transcoder):
    stream = await client.open(SOURCE)
    await transcoder.sockets[0].close()
    await stream.aclose()


async def test_a_stream_that_breaks_off_says_why(client, transcoder):
    stream = await client.open(SOURCE)
    env = pb.Envelope()
    env.failed.stream_id = stream.stream_id
    env.failed.detail = "The source failed"
    await transcoder.sockets[0].send(env.SerializeToString())
    await until(lambda: stream.failure == "The source failed")


async def test_streams_fail_with_the_connection_they_were_opened_on(client, transcoder):
    lost, closed = await client.open(SOURCE), await client.open(SOURCE)
    await closed.aclose()
    await transcoder.sockets[0].close()
    await until(lambda: lost.failure is not None)
    assert closed.failure is None


async def test_a_stream_taken_up_after_its_connection_went_has_failed(
    client, transcoder
):
    stream = await client.open(SOURCE)
    await stream.aclose()
    await transcoder.sockets[0].close()
    await until(lambda: not client.available)
    stream.link.opened(stream)
    assert stream.failure is not None


async def test_it_is_looked_for_until_found_and_again_once_lost(
    transcoder, socket_path
):
    client = TranscoderClient(socket_path, search_interval_s=0.05)
    seen = []
    client.on_available_changed(lambda: seen.append(client.available))
    assert not client.available

    client.start()
    await until(lambda: client.available)
    await transcoder.sockets[0].close()
    await until(lambda: seen == [True, False, True])

    await client.shutdown()
    await asyncio.sleep(0.1)
    assert not client.available
    assert len(transcoder.sockets) == 2


@pytest.mark.parametrize("nonsense", [b"\xff\xff\xff", "text"])
async def test_nonsense_ends_the_connection(client, transcoder, nonsense):
    transcoder.answer = lambda env: None
    waiting = asyncio.create_task(client.open(SOURCE))
    await asyncio.wait_for(transcoder.heard.wait(), 5)
    await transcoder.sockets[0].send(nonsense)
    with pytest.raises(TranscoderUnavailable):
        await waiting


async def test_nothing_secret_is_logged_or_shown(client, caplog):
    caplog.set_level(logging.DEBUG)
    password = "hunter2"
    source = TranscodeSource(
        f"https://h/a?key={password}",
        "audio/flac",
        account=SmbAccount("me", password),
    )
    stream: TranscodedStream = await client.open(source)

    logged = " ".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("transcoder_client")
    )
    # The library abbreviates a frame, so its hex may be all there is of it.
    assert "BINARY" not in logged
    for text in (logged, repr(source), repr(stream)):
        assert password not in text and stream.stream_id not in text


async def test_cancelled_admission_never_retries_a_replaced_generation(client, transcoder):
    def busy(env):
        reply = pb.Envelope()
        reply.refused.stream_id = env.open.stream_id
        reply.refused.reason = pb.Refused.REASON_BUSY
        return reply

    transcoder.takes_in = False
    transcoder.answer = busy
    pending = asyncio.create_task(client.begin(SOURCE, playback=pb.Playback(generation=1)))
    await until(lambda: len(transcoder.told) >= 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await transcoder.told_to_close()
    count = len(transcoder.told)
    transcoder.takes_in = True
    transcoder.answer = lambda env: opened(env.open.stream_id)
    current = await client.begin(SOURCE, playback=pb.Playback(generation=2))
    await current.opened()
    await asyncio.sleep(0.03)
    assert len(transcoder.told) == count + 1
    assert transcoder.told[-1].open.playback.generation == 2
    await current.aclose()


async def test_oversized_history_cannot_disconnect_other_readers(client, transcoder):
    stream = await client.open(SOURCE)
    playback = pb.Playback(generation=2)
    playback.history.add().source.uri = "a" * 65536
    with pytest.raises(TranscodeRefused):
        await client.begin(SOURCE, playback=playback)
    assert client.available and not stream.failure
    assert len(transcoder.told) == 1
    await stream.aclose()
