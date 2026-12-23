"""Streams are opened on the transcoder, which only ever listens."""

import asyncio
import logging

import pytest
from websockets.asyncio.server import serve

from kalinka_server.transcoder_client import (
    SmbAccount,
    TranscodedStream,
    TranscodeOutput,
    TranscoderClient,
    TranscodeRefused,
    TranscoderUnavailable,
    TranscodeSource,
)
from kalinka_server.transcoder_proto import transcoder_pb2 as pb

SOURCE = TranscodeSource("file:///music/a.flac", "audio/flac")


def opened(stream_id: str) -> pb.Envelope:
    env = pb.Envelope()
    env.opened.stream_id = stream_id
    env.opened.path = f"/stream/{stream_id}"
    env.opened.media_type = "audio/flac"
    env.opened.source_format.sample_rate_hz = 96000
    env.opened.output_format.sample_rate_hz = 48000
    env.opened.duration_ms = 1234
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
        self.port = 0

    async def handle(self, socket) -> None:
        self.paths.append(socket.request.path)
        self.sockets.append(socket)
        async for data in socket:
            env = pb.Envelope.FromString(data)
            self.told.append(env)
            self.heard.set()
            answer = self.answer(env) if env.WhichOneof("payload") == "open" else None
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
async def transcoder():
    fake = FakeTranscoder()
    async with serve(fake.handle, "127.0.0.1", 0) as server:
        fake.port = server.sockets[0].getsockname()[1]
        yield fake


@pytest.fixture
async def failures():
    return asyncio.Queue()


@pytest.fixture
async def client(transcoder, failures):
    client = TranscoderClient(
        f"127.0.0.1:{transcoder.port}",
        open_timeout_s=0.3,
        on_failed=lambda *failure: failures.put_nowait(failure),
    )
    yield client
    await client.shutdown()


async def test_an_open_track_comes_back_as_a_stream(client, transcoder):
    source = TranscodeSource(
        "smb://nas/music/a b.flac",
        "audio/flac",
        start_offset_ms=1500,
        frame_range=(10, 20, 44100),
        account=SmbAccount("me", "secret", "HOME"),
    )

    stream = await client.open(source, TranscodeOutput(sample_rate_hz=48000))

    assert stream.url == f"http://127.0.0.1:{transcoder.port}/stream/{stream.stream_id}"
    assert stream.duration_ms == 1234
    assert stream.source_format.sample_rate == 96000
    assert stream.output_format.sample_rate == 48000
    assert [step.kind for step in stream.signal_path.steps] == ["resample"]
    assert transcoder.paths == ["/v1"]
    request = transcoder.told[0].open
    assert len(request.stream_id) >= 16
    assert request.source.uri == source.uri
    assert request.source.start_offset_ms == 1500
    assert request.source.frame_range.end_frame == 20
    assert request.source.smb.password == "secret"
    assert request.output.sample_rate_hz == 48000
    assert request.output.bits_per_sample == 0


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
    await client.close(stream)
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


async def test_no_transcoder_is_an_error_of_its_own(unused_port):
    with pytest.raises(TranscoderUnavailable):
        await TranscoderClient(f"127.0.0.1:{unused_port}").open(SOURCE)


@pytest.fixture
async def unused_port():
    async with serve(lambda _: None, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
    return port


async def test_a_silent_transcoder_is_unavailable_and_told_to_drop_it(
    client, transcoder
):
    transcoder.answer = lambda env: None
    with pytest.raises(TranscoderUnavailable):
        await client.open(SOURCE)
    assert await transcoder.told_to_close() == transcoder.told[0].open.stream_id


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
    await client.close(stream)


async def test_a_stream_that_breaks_off_is_reported(client, transcoder, failures):
    stream = await client.open(SOURCE)
    env = pb.Envelope()
    env.failed.stream_id = stream.stream_id
    env.failed.detail = "The source failed"
    await transcoder.sockets[0].send(env.SerializeToString())
    failure = await asyncio.wait_for(failures.get(), 5)
    assert failure == (stream.stream_id, "The source failed")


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
