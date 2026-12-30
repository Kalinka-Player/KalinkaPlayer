"""Fragments the server's transcoder decodes for the embedder."""

import asyncio
import http.server
import io
import logging
import multiprocessing
import struct
import threading

import aiohttp
import numpy as np
import pytest
import pytest_asyncio
from kalinka_plugin_localfiles.audio_formats import ANALYSIS_REFUSALS, analysis_refusal
from kalinka_plugin_localfiles.cue_audio import CueSegment
from kalinka_plugin_localfiles.embedder.clap_onnx import sampled_fragments
from kalinka_plugin_localfiles.fragment_stream import fragment_stream
from kalinka_plugin_localfiles.storage import FileStat, SmbCredentials, StorageResolver
from kalinka_plugin_localfiles.storage.local import LocalStorage
from kalinka_plugin_localfiles.storage.smb import SmbStorage
from kalinka_plugin_localfiles.transcoded_audio import (
    FragmentClient,
    FragmentServer,
    FragmentsDenied,
    FragmentsUnavailable,
    FragmentsUnsupported,
    wav_samples,
)
from kalinka_plugin_sdk.transcoder import TranscodeRefused, TranscoderUnavailable

from tests.embedder_fakes import (
    fake_worker,
    job_states,
    seeded_library,
)


def wav(samples: np.ndarray, stated: int | None = None) -> bytes:
    body = samples.astype("<i4").tobytes()
    size = len(body) if stated is None else stated
    return (
        struct.pack("<4sI4s4sI", b"RIFF", 0xFFFFFFFF, b"WAVE", b"fmt ", 16)
        + struct.pack("<HHIIHH", 1, 1, 48000, 192000, 4, 32)
        + struct.pack("<4sI", b"data", size)
        + body
    )


class Audio:
    media_type = "audio/wav"
    duration_ms = None

    def __init__(self, url):
        self.url = url
        self.closed = False

    async def aclose(self):
        self.closed = True


class Transcoder:
    def __init__(self, url):
        self.available = True
        self.url = url
        self.refusal = None
        self.asked = []
        self.streams = []

    async def open(self, source, output):
        self.asked.append((source, output))
        if self.refusal is not None:
            raise self.refusal
        self.streams.append(Audio(self.url))
        return self.streams[-1]


@pytest.fixture
def body():
    return [wav(np.array([0, 2**30, -(2**31)]))]


@pytest.fixture
def url(body):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body[0])

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/stream/1"
    server.shutdown()
    server.server_close()


@pytest.fixture
def transcoder(url):
    return Transcoder(url)


@pytest_asyncio.fixture
async def client(transcoder):
    storages = [
        SmbStorage(SmbCredentials("HOME\\me", "secret")),
        LocalStorage(),
    ]
    resolver = StorageResolver(storages)
    queues = multiprocessing.Queue(), multiprocessing.Queue()
    server = FragmentServer(transcoder, lambda: resolver, *queues)
    server.start()
    yield FragmentClient(*queues, timeout=5)
    await server.stop()
    for q in queues:
        q.close()
        q.join_thread()


async def joins(queues) -> bool:
    """Whether the queues can be let go of, as the plugin's shutdown does."""

    def join():
        for q in queues:
            q.close()
            q.join_thread()

    joining = threading.Thread(target=join, daemon=True)
    joining.start()
    await asyncio.to_thread(joining.join, 5)
    return not joining.is_alive()


async def read(client, path="/m/a.dsf", start=12.5, segment=None):
    return await asyncio.to_thread(client.read, path, segment, start, 10.0, 48000)


def asking(path):
    """What the client puts to the server for a fragment."""
    return {
        "path": path,
        "start_ms": 0,
        "length_ms": 10_000,
        "sample_rate": 48000,
        "frame_range": None,
    }


@pytest.mark.asyncio
async def test_a_fragment_comes_back_as_samples(client, transcoder):
    samples = await read(client)

    assert samples.dtype == np.float32
    assert samples.tolist() == [0.0, 0.5, -1.0]
    ((source, output),) = transcoder.asked
    assert source.uri == "file:///m/a.dsf"
    assert (source.start_offset_ms, source.length_ms) == (12_500, 10_000)
    assert (source.frame_range, source.approximate_start) == (None, True)
    assert (output.media_type, output.sample_rate_hz) == ("audio/wav", 48000)
    assert (output.channels, output.bits_per_sample) == (1, 32)
    assert transcoder.streams[0].closed


@pytest.mark.asyncio
async def test_a_fragment_of_a_cue_track_counts_from_its_own_start(client, transcoder):
    track = CueSegment(441_000, 4_410_000, 44_100, 2, "int16")
    await read(client, "/m/disc.flac", segment=track)
    source = transcoder.asked[0][0]
    assert source.frame_range == (441_000, 4_410_000, 44_100)
    assert source.start_offset_ms == 12_500


@pytest.mark.asyncio
async def test_a_share_is_read_as_its_own_user(client, transcoder, monkeypatch):
    monkeypatch.setattr(SmbStorage, "stat", lambda *_: FileStat(42, 0, False))
    await read(client, "smb://nas/music/a b.flac")
    source = transcoder.asked[0][0]
    assert source.uri == "smb://nas/music/a b.flac"
    assert (source.account.domain, source.account.username) == ("HOME", "me")
    assert "secret" not in repr(source)


@pytest.mark.asyncio
async def test_changed_share_login_is_checked_before_handoff(transcoder, monkeypatch):
    first = SmbStorage(SmbCredentials("first", "old"))
    changed = SmbStorage(SmbCredentials("changed", "new"))
    current = StorageResolver([first])
    checked = []

    def verify(storage, path):
        checked.append(storage)
        if storage is changed:
            raise PermissionError()
        return FileStat(42, 0, False)

    monkeypatch.setattr(SmbStorage, "stat", verify)
    server = FragmentServer(transcoder, lambda: current, None, None)
    request = asking("smb://nas/music/a.dsf")
    assert "wav" in await server._answer(request)
    current = StorageResolver([changed])
    assert (await server._answer(request))["refused"] == "denied"
    assert checked == [first, changed]
    assert len(transcoder.asked) == 1
    first.close()
    changed.close()


def test_a_share_that_must_be_encrypted_is_nobody_elses_to_read():
    path = "smb://nas/music/a.flac"
    assert SmbStorage(SmbCredentials("me", "pw", True)).smb_url(path) is None
    assert SmbStorage().smb_url(path).account is None
    assert LocalStorage().smb_url("/m/a.flac") is None


@pytest.mark.asyncio
async def test_encrypted_share_serves_just_the_requested_ranges(
    transcoder, monkeypatch, caplog
):
    storage = SmbStorage(SmbCredentials("me", "secret", True))
    path = "smb://nas/m/a.dsf"
    data = b"0123456789"
    opened = []
    reads = []

    class CountingFile(io.BytesIO):
        def read(self, size):
            reads.append((self.tell(), size))
            return super().read(size)

    def open_file(name, **kwargs):
        opened.append(name)
        return CountingFile(data)

    monkeypatch.setattr(storage, "stat", lambda _: FileStat(len(data), 0, False))
    monkeypatch.setattr(storage, "open", open_file)
    resolver = StorageResolver([storage])
    server = FragmentServer(transcoder, lambda: resolver, None, None)
    original_open = transcoder.open
    caplog.set_level(logging.DEBUG)
    async with aiohttp.ClientSession() as client:

        async def decode(source, output):
            assert source.uri.startswith("http://127.0.0.1:")
            assert source.account is None and "secret" not in source.uri
            assert "a.dsf" not in source.uri
            assert source.start_offset_ms == 1234 and source.length_ms == 10_000
            async with client.head(source.uri) as head:
                assert head.status == 200 and head.content_length == len(data)
            async with client.get(source.uri + "/other") as other:
                assert other.status == 404
            for spans in [("12-",), ("-0",), ("-00",), ("1-2", "5-6")]:
                headers = [("Range", "bytes=" + span) for span in spans]
                async with client.get(source.uri, headers=headers) as invalid:
                    assert invalid.status == 416
                    assert invalid.headers["Content-Range"] == "bytes */10"
            assert not reads
            for span, expected in [("7-", b"789"), ("1-3", b"123"), ("-2", b"89")]:
                headers = {"Range": "bytes=" + span}
                async with client.get(source.uri, headers=headers) as part:
                    assert part.status == 206
                    assert await part.read() == expected
            return await original_open(source, output)

        transcoder.open = decode
        result = await server._fragment(dict(asking(path), start_ms=1234))
        assert result == wav(np.array([0, 2**30, -(2**31)]))
        uri = transcoder.asked[0][0].uri
        with pytest.raises(aiohttp.ClientConnectionError):
            await client.get(uri)
    assert opened == [path] and reads == [(7, 3), (1, 3), (8, 2)]
    assert uri.split("/")[-1] not in caplog.text
    storage.close()


@pytest.mark.asyncio
async def test_denied_encrypted_read_survives_the_transcoder_error(
    transcoder, monkeypatch
):
    storage = SmbStorage(SmbCredentials("me", "secret", True))

    def refuse(*args, **kwargs):
        raise PermissionError("access denied")

    async def decode(source, output):
        async with aiohttp.ClientSession() as client:
            async with client.get(source.uri) as response:
                assert response.status == 403
        raise TranscodeRefused("unreadable", "HTTP error")

    monkeypatch.setattr(storage, "stat", lambda _: FileStat(42, 0, False))
    monkeypatch.setattr(storage, "open", refuse)
    transcoder.open = decode
    server = FragmentServer(transcoder, lambda: StorageResolver([storage]), None, None)
    answer = await server._answer(asking("smb://nas/m/a.flac"))
    assert answer == {"refused": "denied"}
    storage.close()


@pytest.mark.asyncio
async def test_interrupted_share_read_can_resume_at_the_missing_byte(monkeypatch):
    storage = SmbStorage(SmbCredentials("me", "secret", True))
    data = b"0123456789"

    class Interrupted(io.BytesIO):
        interrupted = False

        def read(self, size):
            if self.tell() == 4 and not self.interrupted:
                self.interrupted = True
                return b""
            return super().read(size)

    monkeypatch.setattr("kalinka_plugin_localfiles.fragment_stream._BLOCK_BYTES", 4)
    monkeypatch.setattr(storage, "stat", lambda _: FileStat(len(data), 0, False))
    monkeypatch.setattr(storage, "open", lambda *a, **kw: Interrupted(data))
    async with fragment_stream(storage, "smb://nas/m/a.dsf") as uri:
        async with aiohttp.ClientSession() as client:
            async with client.get(uri) as response:
                assert await response.content.readexactly(4) == data[:4]
                with pytest.raises(aiohttp.ClientPayloadError):
                    await asyncio.wait_for(response.read(), 2)
            async with client.get(uri, headers={"Range": "bytes=4-"}) as response:
                assert await response.read() == data[4:]
    storage.close()


@pytest.mark.asyncio
async def test_shutdown_closes_the_loopback_reader_while_open_is_stalled(
    transcoder, monkeypatch
):
    storage = SmbStorage(SmbCredentials("me", "secret", True))
    monkeypatch.setattr(storage, "stat", lambda _: FileStat(100, 0, False))
    queues = multiprocessing.Queue(), multiprocessing.Queue()
    server = FragmentServer(transcoder, lambda: StorageResolver([storage]), *queues)
    opened = asyncio.get_running_loop().create_future()
    cancelled = asyncio.Event()

    async def stall(source, _output):
        opened.set_result(source.uri)
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    transcoder.open = stall
    server.start()
    thread = server._thread
    queues[0].put(asking("smb://nas/m/a.dsf"))
    uri = await asyncio.wait_for(opened, 2)
    queues[0].put(asking("smb://nas/m/queued.dsf"))
    await asyncio.wait_for(server.stop(), 2)
    assert cancelled.is_set()
    assert not thread.is_alive()
    assert await joins(queues)
    async with aiohttp.ClientSession() as client:
        with pytest.raises(aiohttp.ClientConnectionError):
            await client.get(uri)
    storage.close()


@pytest.mark.asyncio
async def test_missing_storage_is_not_a_permanent_codec_refusal(transcoder):
    server = FragmentServer(transcoder, lambda: StorageResolver([]), None, None)
    answer = await server._answer(asking("smb://nas/m/a.dsf"))
    assert answer["refused"] == "unreadable"
    assert not transcoder.asked


@pytest.mark.asyncio
async def test_a_fragment_nobody_took_does_not_hold_up_the_shutdown(transcoder, body):
    body[0] = wav(np.zeros(480_000, dtype=np.int32))
    queues = multiprocessing.Queue(), multiprocessing.Queue()
    server = FragmentServer(transcoder, lambda: StorageResolver([LocalStorage()]), *queues)
    server.start()
    queues[0].put(asking("/m/a.dsf"))
    async with asyncio.timeout(5):
        while not transcoder.streams or not transcoder.streams[0].closed:
            await asyncio.sleep(0.01)
    await server.stop()
    assert await joins(queues)


@pytest.mark.asyncio
async def test_a_worker_killed_as_it_asked_does_not_hold_up_the_shutdown(
    transcoder, monkeypatch
):
    monkeypatch.setattr(
        "kalinka_plugin_localfiles.transcoded_audio._STOP_TIMEOUT_S", 0.1
    )
    queues = multiprocessing.Queue(), multiprocessing.Queue()
    server = FragmentServer(transcoder, lambda: None, *queues)
    server.start()
    # The lock a writer holds, which nobody releases for a killed one.
    queues[0]._wlock.acquire()
    try:
        await server.stop()
        assert await joins(queues)
    finally:
        queues[0]._wlock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal, raised",
    [
        (TranscoderUnavailable("did not answer"), OSError),
        (TimeoutError(), OSError),
        (PermissionError(), FragmentsDenied),
        (TranscodeRefused("busy", "full"), FragmentsUnavailable),
        (TranscodeRefused("unsupported", "no such codec"), FragmentsUnsupported),
        (TranscodeRefused("unreadable", "no such file"), OSError),
    ],
)
async def test_what_went_wrong_reaches_the_worker(client, transcoder, refusal, raised):
    transcoder.refusal = refusal
    with pytest.raises(raised):
        await read(client)
    transcoder.refusal = None
    assert (await read(client)).size == 3


@pytest.mark.asyncio
async def test_a_transcoder_lost_as_it_is_asked_is_no_fault_of_the_track(
    client, transcoder
):
    async def lose(_source, _output):
        transcoder.available = False
        raise TranscoderUnavailable("gone")

    transcoder.open = lose
    with pytest.raises(FragmentsUnavailable):
        await read(client)


@pytest.mark.asyncio
async def test_an_absent_transcoder_is_not_asked(client, transcoder):
    assert await asyncio.to_thread(lambda: client.available)
    transcoder.available = False
    assert not await asyncio.to_thread(lambda: client.available)
    with pytest.raises(FragmentsUnavailable):
        await read(client)
    assert not transcoder.asked


def test_a_wav_of_unknown_length_is_read_to_its_end():
    assert wav_samples(wav(np.array([2**30]), stated=0xFFFFFFFF)).tolist() == [0.5]
    with pytest.raises(OSError):
        wav_samples(b"RIFF")


def test_fragments_are_placed_as_the_local_decoder_places_them():
    asked = []

    def read(start, length, rate):
        asked.append((start, length, rate))
        return np.ones(rate * 4, dtype=np.float32)

    fragments = list(sampled_fragments(100.0, read))

    assert asked == [(25.0, 10.0, 48000), (50.0, 10.0, 48000), (75.0, 10.0, 48000)]
    assert [len(f) for f in fragments] == [480000] * 3
    assert list(sampled_fragments(5.0, lambda *_: np.empty(0, np.float32))) == []


def test_every_refusal_can_be_recognised_again():
    for path in ("a.dsf", "a.m4a", "a.aac", "a.mpc"):
        assert analysis_refusal(path) in ANALYSIS_REFUSALS


class Fragments:
    """A FragmentClient whose answer the test decides."""

    def __init__(self, error=None, available=True):
        self.error = error
        self.available = available
        self.read_from = []
        self.places = []

    def read(self, path, segment, start_s, *_length):
        self.read_from.append(path.rsplit("/", 1)[-1])
        self.places.append((segment, start_s))
        if self.error is not None:
            raise self.error
        return np.zeros(4, np.float32)


async def embed(tmp_path, fragments, suffix, segment=None):
    """One track through one pass; its job, and whether it was read here."""
    config, db = await seeded_library(tmp_path, ["t"])
    async with db._open() as conn:
        await conn.execute(
            "UPDATE tracks SET duration = 5, cue_segment = ?, "
            "file_path = replace(file_path, 'flac', ?)",
            (segment and segment.encode(), suffix),
        )
        await conn.commit()
    (tmp_path / "music" / "t.flac").rename(tmp_path / "music" / f"t.{suffix}")
    worker = fake_worker(config, db)
    worker._transcoded = fragments
    clap = worker._new_clap()
    here = []
    clap.embed_fragments = lambda waves, _name: (
        list(waves), np.ones(512, dtype="float32")
    )[1]
    decode = clap.get_audio_embedding
    clap.get_audio_embedding = lambda *audio: (here.append(1), decode(*audio))[1]
    worker._audio_available = True
    await db.schedule_new_jobs(1)
    await worker._process_clap_batch()
    return worker, db, (await job_states(db, "clap_audio"))["t"][0], bool(here)


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["flac", "dsf", "m4a"])
async def test_the_transcoder_decodes_whatever_the_format(tmp_path, suffix):
    fragments = Fragments()
    _, _, state, here = await embed(tmp_path, fragments, suffix)
    assert (state, here) == ("done", False)
    assert fragments.read_from == [f"t.{suffix}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["flac", "wav"])
async def test_the_transcoder_decodes_a_track_out_of_a_disc_image(tmp_path, suffix):
    track = CueSegment(44_100, 44_100 * 101, 44_100, 2, "int16")
    fragments = Fragments()
    _, _, state, here = await embed(tmp_path, fragments, suffix, track)
    assert (state, here) == ("done", False)
    assert fragments.places == [(track, 25.0), (track, 50.0), (track, 75.0)]


@pytest.mark.asyncio
async def test_a_track_of_a_raw_disc_image_is_read_here(tmp_path):
    fragments = Fragments()
    track = CueSegment(0, 2, 44_100, 2, "int16")
    _, _, state, here = await embed(tmp_path, fragments, "bin", track)
    assert (state, here, fragments.places) == ("done", True, [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [FragmentsUnavailable(), FragmentsUnsupported(), OSError()]
)
async def test_what_can_be_decoded_here_needs_no_transcoder(tmp_path, error):
    _, _, state, here = await embed(tmp_path, Fragments(error), "flac")
    assert (state, here) == ("done", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix, state", [("flac", "done"), ("dsf", "pending")])
async def test_a_file_the_transcoder_cannot_read_is_named_in_the_log(
    tmp_path, caplog, suffix, state
):
    caplog.set_level(logging.INFO)
    fragments = Fragments(OSError("seek failed"))
    assert (await embed(tmp_path, fragments, suffix))[2:] == (state, suffix == "flac")
    assert any(
        f"/t.{suffix}" in line and "seek failed" in line for line in caplog.messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["flac", "dsf"])
async def test_a_file_we_may_not_read_is_not_given_to_the_transcoder(
    tmp_path, monkeypatch, suffix
):
    def refuse(_storage, _path):
        raise PermissionError("the user name or password is wrong")

    monkeypatch.setattr(LocalStorage, "stat", refuse)
    fragments = Fragments()
    await embed(tmp_path, fragments, suffix)
    assert fragments.read_from == []


@pytest.mark.asyncio
async def test_refused_share_login_does_not_fall_back_to_worker_credentials(tmp_path):
    _, _, state, here = await embed(tmp_path, Fragments(FragmentsDenied()), "flac")
    assert (state, here) == ("deferred", False)


@pytest.mark.asyncio
async def test_a_track_only_the_transcoder_decodes_waits_while_it_is_busy(tmp_path):
    _, _, state, here = await embed(tmp_path, Fragments(FragmentsUnavailable()), "dsf")
    assert (state, here) == ("deferred", False)


@pytest.mark.asyncio
async def test_a_track_nothing_decodes_fails_for_good(tmp_path):
    fragments = Fragments(FragmentsUnsupported("no such codec"))
    worker, db, state, _ = await embed(tmp_path, fragments, "dsf")
    assert state == "failed"
    await worker._requeue_undecodable()
    assert (await job_states(db, "clap_audio"))["t"][0] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["missing_transcoder", "legacy_storage_refusal"])
async def test_recoverable_failures_resume_when_the_transcoder_returns(
    tmp_path, monkeypatch, reason
):
    monkeypatch.setattr(
        "kalinka_plugin_localfiles.embedder.embedder.CLAP_MODEL_VERSION", 1
    )
    if reason == "legacy_storage_refusal":
        fragments = Fragments(
            FragmentsUnsupported("the transcoder cannot reach this storage")
        )
    else:
        fragments = Fragments(available=False)
    worker, db, state, _ = await embed(tmp_path, fragments, "dsf")
    assert state == "failed"
    fragments.available = False
    await worker._requeue_undecodable()
    assert (await job_states(db, "clap_audio"))["t"][0] == "failed"
    fragments.available = True
    fragments.error = None
    await worker._requeue_undecodable()
    assert (await job_states(db, "clap_audio"))["t"] == ("pending", 0)
    await worker._process_clap_batch()
    assert (await job_states(db, "clap_audio"))["t"][0] == "done"
