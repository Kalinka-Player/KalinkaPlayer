#!/usr/bin/env python3
"""The librarian (Phase 2b) runs the indexer and enricher worker loops in one
process, wired by an in-process asyncio queue instead of a cross-process
multiprocessing queue. These cover the handoff contract and that the
orchestrator points both worker modules at the same queue object.
"""

import asyncio
import multiprocessing

import pytest
import pytest_asyncio

from kalinka_plugin_localfiles import config_model, librarian
from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer import indexer as indexer_mod
from kalinka_plugin_localfiles.scan_control import SharedFlag
from kalinka_plugin_localfiles.enricher import enricher as enricher_mod


@pytest.mark.asyncio
async def test_trigger_enricher_update_puts_on_shared_queue():
    q: asyncio.Queue = asyncio.Queue()
    indexer_mod._enricher_queue = q
    try:
        await indexer_mod.trigger_enricher_update("enrich")
        assert q.get_nowait() == "enrich"
    finally:
        indexer_mod._enricher_queue = None


@pytest.mark.asyncio
async def test_trigger_enricher_update_noop_without_queue():
    indexer_mod._enricher_queue = None
    # No queue wired (e.g. a unit test exercising FileIndexer alone): the
    # trigger is a silent no-op, not an error.
    await indexer_mod.trigger_enricher_update("enrich")


@pytest_asyncio.fixture
async def config(tmp_path):
    cfg = LocalFilesConfig(
        music_folders=[str(tmp_path / "music")],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
    )
    (tmp_path / "music").mkdir()
    await init_db(cfg.db_path)
    return cfg


@pytest.mark.asyncio
async def test_librarian_wires_one_queue_into_both_workers(config, monkeypatch):
    # Don't run the real worker loops — just observe the wiring async_main does.
    monkeypatch.setattr(indexer_mod, "start_indexer", lambda c, db, scan_control=None: None)
    monkeypatch.setattr(indexer_mod, "start_file_watcher", lambda c: None)
    monkeypatch.setattr(enricher_mod, "start_enricher", lambda *args: None)

    task = asyncio.create_task(librarian.async_main(config, None))
    try:
        await asyncio.sleep(0.05)
        assert isinstance(indexer_mod._enricher_queue, asyncio.Queue)
        # Same object on both sides — the whole point of the merge.
        assert indexer_mod._enricher_queue is enricher_mod._enricher_queue
        assert indexer_mod._shutdown_event is enricher_mod._shutdown_event
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        indexer_mod._enricher_queue = None
        enricher_mod._enricher_queue = None


@pytest.mark.asyncio
async def test_librarian_leaves_queue_unwired_when_enricher_disabled(
    config, monkeypatch
):
    config.enricher.enabled = False
    monkeypatch.setattr(indexer_mod, "start_indexer", lambda c, db, scan_control=None: None)
    monkeypatch.setattr(indexer_mod, "start_file_watcher", lambda c: None)

    def _fail(*a, **k):  # enricher must not be started when disabled
        raise AssertionError("enricher started while disabled")

    monkeypatch.setattr(enricher_mod, "start_enricher", _fail)

    task = asyncio.create_task(librarian.async_main(config, None))
    try:
        await asyncio.sleep(0.05)
        # No drain side, so the indexer's enrich trigger must be a no-op.
        assert indexer_mod._enricher_queue is None
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        indexer_mod._enricher_queue = None


@pytest.mark.asyncio
async def test_approval_wakes_the_idle_enricher_and_disconnect_removes_the_source(
    config, monkeypatch, caplog
):
    monkeypatch.setattr(config_model, "_APPLICATION_KEY", "app-test")
    monkeypatch.setattr(indexer_mod, "start_indexer", lambda *args: None)
    monkeypatch.setattr(indexer_mod, "start_file_watcher", lambda *args: None)
    passes = asyncio.Queue()

    async def record_pass(enricher):
        passes.put_nowait(
            [p.user_key for p in enricher.plugins if isinstance(p, enricher_mod.AcoustIdPlugin)]
        )

    monkeypatch.setattr(enricher_mod.MetadataEnricher, "start", record_pass)
    db = enricher_mod.AsyncEnricherDb(config)
    disconnected = enricher_mod.MetadataEnricher(config, db).compute_fingerprint()
    reader, writer = multiprocessing.Pipe(duplex=False)
    task = asyncio.create_task(librarian.async_main(config, account_reader=reader))
    try:
        with caplog.at_level("DEBUG"):
            writer.send(("custom-app", "account-never-logged"))
            assert await asyncio.wait_for(passes.get(), 3) == ["account-never-logged"]
            assert config.enricher.plugins.acoustid.lookup_key == "custom-app"
            assert await db.get_enrichment_fingerprint() != disconnected
            writer.send(("custom-app", ""))
            async with asyncio.timeout(3):
                while await db.get_enrichment_fingerprint() != disconnected:
                    await asyncio.sleep(0.01)
            assert passes.empty()
            await indexer_mod.trigger_enricher_update("enrich")
            assert await asyncio.wait_for(passes.get(), 3) == []
        assert "account-never-logged" not in caplog.text
    finally:
        writer.close()
        task.cancel()
        await task
        indexer_mod._enricher_queue = None
        enricher_mod._enricher_queue = None


@pytest.mark.asyncio
@pytest.mark.parametrize("told", [True, False])
async def test_the_enricher_is_told_when_music_plays(config, monkeypatch, told):
    monkeypatch.setattr(indexer_mod, "start_indexer", lambda *args: None)
    monkeypatch.setattr(indexer_mod, "start_file_watcher", lambda *args: None)
    started = []
    monkeypatch.setattr(enricher_mod, "start_enricher", lambda *args: started.append(args))
    playing = SharedFlag()

    task = asyncio.create_task(
        librarian.async_main(config, playing=playing if told else None)
    )
    try:
        await asyncio.sleep(0.05)
        ((_, _, is_playing),) = started
        assert not is_playing()
        playing.set()
        assert is_playing() is told
    finally:
        task.cancel()
        await task
        indexer_mod._enricher_queue = None
        enricher_mod._enricher_queue = None
