"""Levels from the renderer playback comes out of, to the clients on
/meter/ws: asked for only while a client watches."""

import asyncio
import json

import pytest

from kalinka_server.level_meter import LevelRelay
from kalinka_server.renderer_proto import renderer_pb2 as pb
from kalinka_server.renderer_registry import RendererRegistry
from kalinka_server.renderer_sessions import SessionPool

from tests.sim_renderer import SimRenderer

SETTLE_S = 0.05


class FakeSocket:
    """A client's /meter/ws socket: takes what is sent, leaves when told."""

    def __init__(self, spectrum: bool = False):
        self.sent: list = []
        self.query_params = {"spectrum": "1"} if spectrum else {}
        self._gone = asyncio.Event()

    async def accept(self) -> None:
        pass

    async def receive(self) -> dict:
        await self._gone.wait()
        return {"type": "websocket.disconnect"}

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    def leave(self) -> None:
        self._gone.set()

    def levels(self) -> list[pb.Levels]:
        return [pb.Levels.FromString(f) for f in self.sent if isinstance(f, bytes)]


def levels(peak: float) -> pb.Levels:
    return pb.Levels(window_us=10000, peak=[peak, peak], rms=[peak, peak])


@pytest.fixture
def registry():
    return RendererRegistry(offline_timeout_s=30.0)


@pytest.fixture
def pool(registry):
    return SessionPool(registry, "test-server-id")


@pytest.fixture
def relay(registry, pool):
    return LevelRelay(registry, pool)


@pytest.fixture
def renderer(registry, pool):
    sim = SimRenderer(registry, pool)
    sim.levels = True
    sim.spectrum = True
    sim.connect()
    return sim


async def watch(
    relay: LevelRelay, spectrum: bool = False
) -> tuple[FakeSocket, asyncio.Task]:
    socket = FakeSocket(spectrum)
    task = asyncio.create_task(relay.serve(socket))
    await asyncio.sleep(SETTLE_S)
    return socket, task


async def test_a_watching_client_has_the_renderer_measure_until_it_leaves(
    relay, renderer, pool
):
    await pool.open(renderer.RENDERER_ID)
    assert not renderer.metering

    socket, task = await watch(relay)
    assert renderer.metering and not renderer.metering_spectrum
    assert socket.sent[0] == {"metering": True, "spectrum": True}

    socket.leave()
    await task
    await asyncio.sleep(SETTLE_S)
    assert not renderer.metering


async def test_a_session_opened_while_watched_is_asked_to_measure(
    relay, renderer, pool
):
    socket, task = await watch(relay)
    assert not renderer.metering
    await pool.open(renderer.RENDERER_ID)
    await asyncio.sleep(SETTLE_S)
    assert renderer.metering
    socket.leave()
    await task


async def test_a_client_that_comes_while_the_session_opens_has_it_measure_once_open(
    relay, renderer, pool
):
    answer = asyncio.Event()
    send_session_open = renderer.send_session_open

    async def answer_later(*args, **kwargs) -> None:
        await answer.wait()
        await send_session_open(*args, **kwargs)

    renderer.send_session_open = answer_later
    opening = asyncio.create_task(pool.open(renderer.RENDERER_ID))
    await asyncio.sleep(SETTLE_S)
    socket, task = await watch(relay)
    assert not renderer.metering

    answer.set()
    await opening
    await asyncio.sleep(SETTLE_S)
    assert renderer.metering
    socket.leave()
    await task


async def test_a_renderer_that_comes_to_measure_is_asked_and_its_clients_told(
    relay, registry, pool
):
    sim = SimRenderer(registry, pool)
    sim.connect()
    await pool.open(sim.RENDERER_ID)
    socket, task = await watch(relay)
    assert socket.sent == [{"metering": False, "spectrum": False}]

    sim.levels = True
    sim.announce_capabilities(sim.capabilities)
    await asyncio.sleep(SETTLE_S)
    assert socket.sent[-1] == {"metering": True, "spectrum": False}
    assert sim.metering

    sim.levels = False
    sim.announce_capabilities(sim.capabilities)
    await asyncio.sleep(SETTLE_S)
    assert socket.sent[-1] == {"metering": False, "spectrum": False}
    assert not sim.metering
    socket.leave()
    await task


async def test_a_client_that_comes_while_the_link_is_down_has_it_measure_once_back(
    relay, renderer, pool
):
    await pool.open(renderer.RENDERER_ID)
    renderer.drop_link()
    socket, task = await watch(relay)
    assert not renderer.metering

    await renderer.relink()
    await asyncio.sleep(SETTLE_S)
    assert renderer.metering
    socket.leave()
    await task


async def test_the_last_client_leaving_while_the_link_is_down_stops_it_once_back(
    relay, renderer, pool
):
    await pool.open(renderer.RENDERER_ID)
    socket, task = await watch(relay)
    assert renderer.metering
    renderer.drop_link()
    socket.leave()
    await task
    await asyncio.sleep(SETTLE_S)
    # Not told while away, it measures on.
    assert renderer.metering

    await renderer.relink()
    await asyncio.sleep(SETTLE_S)
    assert not renderer.metering


async def test_a_resumed_session_watched_throughout_is_asked_once_more(
    relay, renderer, pool
):
    await pool.open(renderer.RENDERER_ID)
    socket, task = await watch(relay, spectrum=True)
    renderer.drop_link()
    await asyncio.sleep(SETTLE_S)
    await renderer.relink()
    await asyncio.sleep(SETTLE_S)
    asks = [c.meter_levels for c in renderer.commands if c.HasField("meter_levels")]
    assert [(a.enabled, a.spectrum) for a in asks] == [(True, True), (True, True)]
    socket.leave()
    await task


async def test_levels_reach_every_watching_client_as_sent(relay, renderer, pool):
    await pool.open(renderer.RENDERER_ID)
    first, first_task = await watch(relay)
    second, second_task = await watch(relay)

    renderer.report_levels(levels(0.5))
    await asyncio.sleep(SETTLE_S)

    for socket in (first, second):
        assert socket.levels() == [levels(0.5)]
    first.leave()
    second.leave()
    await asyncio.gather(first_task, second_task)


async def test_a_renderer_that_cannot_measure_is_never_asked(relay, registry, pool):
    old = SimRenderer(registry, pool)
    old.connect()
    await pool.open(old.RENDERER_ID)

    socket, task = await watch(relay)
    assert socket.sent == [{"metering": False, "spectrum": False}]
    assert not any(c.WhichOneof("op") == "meter_levels" for c in old.commands)
    socket.leave()
    await task


async def test_levels_from_a_renderer_playback_does_not_come_out_of_are_dropped(
    relay, registry, renderer, pool
):
    other = SimRenderer(registry, pool, renderer_id="other-renderer")
    other.levels = True
    other.connect()
    registry.select(renderer.RENDERER_ID)
    await pool.open(renderer.RENDERER_ID)
    await pool.open(other.RENDERER_ID)
    socket, task = await watch(relay)
    assert renderer.metering and not other.metering

    other.report_levels(levels(0.25))
    renderer.report_levels(levels(0.5))
    await asyncio.sleep(SETTLE_S)
    assert socket.levels() == [levels(0.5)]
    socket.leave()
    await task


async def test_a_client_far_behind_loses_the_oldest_levels(relay, renderer, pool):
    await pool.open(renderer.RENDERER_ID)
    socket = FakeSocket()
    stalled = asyncio.Event()

    async def stall(data: bytes) -> None:
        await stalled.wait()
        socket.sent.append(data)

    socket.send_bytes = stall
    task = asyncio.create_task(relay.serve(socket))
    await asyncio.sleep(SETTLE_S)
    for step in range(60):
        renderer.report_levels(levels(step / 100))
    stalled.set()
    await asyncio.sleep(SETTLE_S)

    peaks = [round(frame.peak[0], 2) for frame in socket.levels()]
    # The frame being sent when it stalled, then the newest that fit.
    assert peaks[-1] == 0.59
    assert len(peaks) <= 26
    socket.leave()
    await task


async def test_a_client_far_behind_still_hears_the_latest_status(relay, renderer, pool):
    await pool.open(renderer.RENDERER_ID)
    socket = FakeSocket(spectrum=True)
    stalled = asyncio.Event()

    async def stall(data: bytes) -> None:
        await stalled.wait()
        socket.sent.append(data)

    socket.send_bytes = stall
    task = asyncio.create_task(relay.serve(socket))
    await asyncio.sleep(SETTLE_S)
    renderer.report_levels(levels(0.0))
    await asyncio.sleep(SETTLE_S)
    renderer.spectrum = False
    renderer.announce_capabilities(renderer.capabilities)
    renderer.spectrum = True
    renderer.announce_capabilities(renderer.capabilities)
    for step in range(1, 60):
        renderer.report_levels(levels(step / 100))
    stalled.set()
    await asyncio.sleep(SETTLE_S)

    statuses = [frame for frame in socket.sent if isinstance(frame, dict)]
    # The one it started with, then only the latest: the one between was out
    # of date before it could go.
    assert statuses == [
        {"metering": True, "spectrum": True},
        {"metering": True, "spectrum": True},
    ]
    assert round(socket.levels()[-1].peak[0], 2) == 0.59
    socket.leave()
    await task


async def test_the_spectrum_is_measured_while_a_client_that_wants_it_watches(
    relay, renderer, pool
):
    await pool.open(renderer.RENDERER_ID)
    plain, plain_task = await watch(relay)
    assert renderer.metering and not renderer.metering_spectrum

    spectral, spectral_task = await watch(relay, spectrum=True)
    assert renderer.metering and renderer.metering_spectrum

    frame = levels(0.5)
    frame.bands = 2
    frame.spectrum = bytes([10, 200])
    renderer.report_levels(frame)
    await asyncio.sleep(SETTLE_S)
    # Everyone gets the same frames.
    assert plain.levels() == spectral.levels() == [frame]

    spectral.leave()
    await spectral_task
    await asyncio.sleep(SETTLE_S)
    assert renderer.metering and not renderer.metering_spectrum
    plain.leave()
    await plain_task
    await asyncio.sleep(SETTLE_S)
    assert not renderer.metering


async def test_a_renderer_without_the_spectrum_meters_the_levels_alone(
    relay, registry, pool
):
    sim = SimRenderer(registry, pool)
    sim.levels = True
    sim.connect()
    await pool.open(sim.RENDERER_ID)

    socket, task = await watch(relay, spectrum=True)
    assert socket.sent == [{"metering": True, "spectrum": False}]
    assert sim.metering and not sim.metering_spectrum
    socket.leave()
    await task
