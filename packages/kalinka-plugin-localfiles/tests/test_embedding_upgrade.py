"""An encoder upgrade rebuilds the library's embeddings on its own: a new
generation or new weights requeue the work at startup, the previous vectors
keep answering search until replaced, and the old model files leave the
cache."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import queue
import time

import aiosqlite
import pytest
from embedder_fakes import fake_worker, seeded_library

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.embedder import clap_onnx
from kalinka_plugin_localfiles.embedder import embedder as embedder_module
from kalinka_plugin_localfiles.embedder.embedder import EmbeddingWorker
from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb
from kalinka_plugin_localfiles.embedding_utils import CLAP_ENCODERS_BEFORE_RECORDING

INT8_TEXT = clap_onnx._MODEL_SHA256["clap_text_encoder"]
MN10_AUDIO = clap_onnx._MODEL_SHA256["clap_audio_encoder"]


async def _indexed_library(tmp_path, generation: int) -> AsyncEmbedderDb:
    """Two tracks whose audio and text a generation fully embedded."""
    db_path = str(tmp_path / "library.db")
    await init_db(db_path)
    async with aiosqlite.connect(db_path) as conn:
        for tid in ("t1", "t2"):
            await conn.execute(
                "INSERT INTO tracks (id, title, file_path, format, enriched, "
                "embedding_clap_audio, embedding_clap_text) "
                "VALUES (?, ?, ?, 'flac', 1, x'01', x'02')",
                (tid, tid, f"/m/{tid}.flac"),
            )
        await conn.commit()
    db = AsyncEmbedderDb(LocalFilesConfig(db_path=db_path))
    await db.schedule_new_jobs(generation)
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("UPDATE embedding_jobs SET status = 'done', attempts = 1")
        await conn.commit()
    return db


async def _jobs(db, stage) -> dict[str, tuple[int, str, int]]:
    async with aiosqlite.connect(db.db_path) as conn:
        cursor = await conn.execute(
            "SELECT entity_id, model_version, status, attempts FROM embedding_jobs "
            "WHERE stage = ?",
            (stage,),
        )
        return {r[0]: (r[1], r[2], r[3]) for r in await cursor.fetchall()}


async def _vectors(db) -> list[tuple]:
    async with aiosqlite.connect(db.db_path) as conn:
        cursor = await conn.execute(
            "SELECT embedding_clap_audio, embedding_clap_text FROM tracks ORDER BY id"
        )
        return await cursor.fetchall()


@pytest.mark.asyncio
async def test_a_job_of_the_current_generation_survives_recovery(tmp_path):
    db = await _indexed_library(tmp_path, generation=3)
    await db.schedule_new_jobs(4)
    await db.schedule_new_jobs(5)
    async with aiosqlite.connect(db.db_path) as conn:
        await conn.execute(
            "UPDATE embedding_jobs SET status = 'done' "
            "WHERE model_version = 5 AND entity_id = 't1'"
        )
        await conn.commit()

    assert await db.recover_stale_jobs(5) == 8

    assert await _jobs(db, "clap_audio") == {
        "t1": (5, "done", 0),
        "t2": (5, "pending", 0),
    }


@pytest.mark.asyncio
async def test_a_prototype_index_embeds_only_its_text_again(tmp_path):
    """Generation 5 started on the MN10 prototype with the fp32 text tower."""
    db = await _indexed_library(tmp_path, generation=5)

    replaced = await db.retire_jobs_of_replaced_encoders(
        {"clap_audio": MN10_AUDIO, "clap_text": INT8_TEXT}
    )
    await db.schedule_new_jobs(5)

    assert replaced == ["clap_text"]
    assert await _jobs(db, "clap_audio") == {t: (5, "done", 1) for t in ("t1", "t2")}
    assert await _jobs(db, "clap_text") == {t: (5, "pending", 0) for t in ("t1", "t2")}
    assert await _vectors(db) == [(b"\x01", b"\x02")] * 2


@pytest.mark.asyncio
async def test_unchanged_encoders_retire_nothing(tmp_path):
    db = await _indexed_library(tmp_path, generation=5)
    digests = {"clap_audio": MN10_AUDIO, "clap_text": INT8_TEXT}
    await db.retire_jobs_of_replaced_encoders(digests)
    await db.schedule_new_jobs(5)

    assert await db.retire_jobs_of_replaced_encoders(digests) == []
    assert len(await _jobs(db, "clap_text")) == 2


@pytest.mark.asyncio
async def test_a_library_without_jobs_only_records_its_encoders(tmp_path):
    db_path = str(tmp_path / "library.db")
    await init_db(db_path)
    db = AsyncEmbedderDb(LocalFilesConfig(db_path=db_path))

    assert await db.retire_jobs_of_replaced_encoders(
        {"clap_audio": MN10_AUDIO, "clap_text": INT8_TEXT}
    ) == []
    async with aiosqlite.connect(db_path) as conn:
        cursor = await conn.execute("SELECT sha256 FROM embedding_encoders WHERE stage = 'clap_text'")
        assert (await cursor.fetchone())[0] == INT8_TEXT


@pytest.mark.asyncio
async def test_new_audio_weights_drop_the_set_aside_audio(tmp_path):
    db = await _indexed_library(tmp_path, generation=5)
    async with aiosqlite.connect(db.db_path) as conn:
        await conn.execute(
            "INSERT INTO embedding_snapshot (track_id, embedding_clap_audio, "
            "embedding_version, removed_at) VALUES ('gone', x'01', 5, 0)"
        )
        await conn.commit()

    replaced = await db.retire_jobs_of_replaced_encoders(
        {"clap_audio": "custom-weights", "clap_text": None}
    )

    assert replaced == ["clap_audio"]
    assert await _jobs(db, "clap_audio") == {}
    assert len(await _jobs(db, "clap_text")) == 2
    async with aiosqlite.connect(db.db_path) as conn:
        cursor = await conn.execute("SELECT COUNT(*) FROM embedding_snapshot")
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_an_unreadable_encoder_keeps_its_record(tmp_path):
    db = await _indexed_library(tmp_path, generation=5)

    assert await db.retire_jobs_of_replaced_encoders({"clap_text": None}) == []
    assert await db.retire_jobs_of_replaced_encoders(
        {"clap_text": CLAP_ENCODERS_BEFORE_RECORDING["clap_text"]}
    ) == []


def test_startup_clears_the_old_models_and_names_the_release_weights(
    tmp_path, monkeypatch
):
    cache = tmp_path / "models"
    cache.mkdir()
    (cache / "clap_text_encoder.onnx").write_bytes(b"fp32")
    monkeypatch.setattr(
        clap_onnx, "download_file", lambda *a, **k: pytest.fail("downloaded")
    )
    config = LocalFilesConfig(db_path=str(tmp_path / "library.db"))
    config.ai_search.model_dir = str(cache)
    worker = EmbeddingWorker(config, AsyncEmbedderDb(config))

    assert worker._prepare_encoders() == {
        "clap_audio": MN10_AUDIO,
        "clap_text": INT8_TEXT,
    }
    assert not (cache / "clap_text_encoder.onnx").exists()


def test_custom_weights_are_named_by_their_content(tmp_path, monkeypatch):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "clap_audio_encoder.onnx").write_bytes(b"htsat")
    config = LocalFilesConfig(db_path=str(tmp_path / "library.db"))
    config.ai_search.model_dir = str(tmp_path / "models")
    config.ai_search.custom_model_dir = str(custom)
    worker = EmbeddingWorker(config, AsyncEmbedderDb(config))

    digests = worker._prepare_encoders()

    assert digests["clap_audio"] == hashlib.sha256(b"htsat").hexdigest()
    assert digests["clap_text"] == INT8_TEXT


async def _generation_4_library(tmp_path, monkeypatch):
    monkeypatch.setattr(embedder_module, "_ensure_package", lambda _name: True)
    config, db = await seeded_library(tmp_path, ["a", "b"], enriched=1)
    await db.schedule_new_jobs(4)
    async with aiosqlite.connect(db.db_path) as conn:
        await conn.execute("UPDATE embedding_jobs SET status = 'done'")
        await conn.commit()
    return config, db


async def _until(condition, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await condition():
            return
        await asyncio.sleep(0.05)
    pytest.fail("condition never held")


@contextlib.asynccontextmanager
async def _running(worker, nudge: bool):
    shutdown = asyncio.Event()
    nudges: queue.Queue = queue.Queue()
    if nudge:
        nudges.put_nowait("nudge")
    task = asyncio.create_task(worker.run(shutdown, nudges))
    try:
        yield
    finally:
        shutdown.set()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_progress_shows_the_rebuild_before_the_first_cycle(tmp_path, monkeypatch):
    config, db = await _generation_4_library(tmp_path, monkeypatch)
    config.ai_search.poll_interval_seconds = 3600

    async def rebuild_queued():
        coverage = await db.get_embedding_coverage()
        return all(
            coverage.get(stage, {}).get("pending") == 2
            for stage in ("clap_audio", "clap_text")
        )

    async with _running(fake_worker(config, db), nudge=False):
        await _until(rebuild_queued)


@pytest.mark.asyncio
async def test_an_upgraded_library_is_embedded_again(tmp_path, monkeypatch):
    config, db = await _generation_4_library(tmp_path, monkeypatch)
    rebuilt = {t: (5, "done") for t in ("a", "b")}

    async def all_rebuilt():
        for stage in ("clap_audio", "clap_text"):
            jobs = await _jobs(db, stage)
            if {t: j[:2] for t, j in jobs.items()} != rebuilt:
                return False
        return True

    async with _running(fake_worker(config, db), nudge=True):
        await _until(all_rebuilt)
