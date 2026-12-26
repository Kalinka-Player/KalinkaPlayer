"""The embedder keeps off the cores while the indexer reads and organizes
files, so a new library is usable sooner."""

from __future__ import annotations

import asyncio
import contextlib
import queue

import pytest
from embedder_fakes import fake_worker, job_states, seeded_library, until_audio_settles

from kalinka_plugin_localfiles.embedder import embedder as embedder_module
from kalinka_plugin_localfiles.scan_control import IndexerBusy


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(embedder_module, "_INDEXER_CHECK_S", 0.01)
    monkeypatch.setattr(embedder_module, "_ensure_package", lambda _name: True)


@contextlib.asynccontextmanager
async def _running(worker):
    shutdown = asyncio.Event()
    nudges: queue.Queue = queue.Queue()
    nudges.put_nowait("nudge")
    task = asyncio.create_task(worker.run(shutdown, nudges))
    try:
        yield
    finally:
        shutdown.set()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_nothing_is_embedded_until_the_indexer_is_done(tmp_path):
    config, db = await seeded_library(tmp_path, ["a", "b"])
    busy = IndexerBusy()
    with contextlib.ExitStack() as scan:
        scan.enter_context(busy.hold())
        async with _running(fake_worker(config, db, busy)):
            await asyncio.sleep(0.3)
            assert await job_states(db, "clap_audio") == {}

            scan.close()
            await until_audio_settles(db)

    assert await job_states(db, "clap_audio") == {n: ("done", 1) for n in "ab"}


@pytest.mark.asyncio
async def test_a_scan_starting_mid_backlog_pauses_it_between_batches(tmp_path):
    config, db = await seeded_library(tmp_path, ["a", "b", "c"])
    config.ai_search.audio_batch_size = 1
    busy = IndexerBusy()
    worker = fake_worker(config, db, busy)
    clap = worker._new_clap()
    embed = clap.get_audio_embedding
    scan = contextlib.ExitStack()
    started = []

    def scan_starts_during_the_first(*audio):
        if not started:
            started.append(scan.enter_context(busy.hold()))
        return embed(*audio)

    clap.get_audio_embedding = scan_starts_during_the_first
    with scan:
        async with _running(worker):
            await asyncio.sleep(0.3)
            states = await job_states(db, "clap_audio")
            assert sorted(s for s, _ in states.values()) == ["done", "pending", "pending"]

            scan.close()
            await until_audio_settles(db)

    assert await job_states(db, "clap_audio") == {n: ("done", 1) for n in "abc"}


@pytest.mark.asyncio
async def test_the_audio_model_idles_out_while_the_indexer_is_busy(tmp_path):
    config, db = await seeded_library(tmp_path, ["a", "b"])
    config.ai_search.audio_batch_size = 1
    config.ai_search.audio_model_idle_timeout_seconds = 1
    busy = IndexerBusy()
    worker = fake_worker(config, db, busy)
    clap = worker._new_clap()
    embed = clap.get_audio_embedding
    scan = contextlib.ExitStack()
    started = []

    def scan_starts_during_the_first(*audio):
        if not started:
            started.append(scan.enter_context(busy.hold()))
        return embed(*audio)

    clap.get_audio_embedding = scan_starts_during_the_first
    with scan:
        async with _running(worker):
            for _ in range(100):
                if started and not clap.is_audio_loaded:
                    break
                await asyncio.sleep(0.05)
            assert started and not clap.is_audio_loaded

            scan.close()
            await until_audio_settles(db)

    assert await job_states(db, "clap_audio") == {n: ("done", 1) for n in "ab"}
