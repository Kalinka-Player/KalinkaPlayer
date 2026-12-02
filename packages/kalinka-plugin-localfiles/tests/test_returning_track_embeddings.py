"""A file that leaves the library and comes back keeps its audio embedding
unless it changed, and is embedded when it never was.

Track ids are path hashes, so a returning file takes its old id. Up to 5.22
its embeddings went with the deleted row while its done jobs stayed, so
nothing embedded it again and search could not find it.
"""

import os

import aiosqlite
import pytest
import pytest_asyncio

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb
from kalinka_plugin_localfiles.embedding_utils import CLAP_MODEL_VERSION
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.storage.local import LocalStorage

AUDIO = bytes(range(256)) * 2
TEXT = bytes(range(255, -1, -1)) * 2


@pytest.fixture
def fast_probe(monkeypatch):
    async def probe_once(self, root, deadline_s=None):
        return await self.probe_root(root)

    monkeypatch.setattr(LocalStorage, "await_root_available", probe_once)


@pytest_asyncio.fixture
async def library(tmp_path, fast_probe):
    """An indexed ``a.flac``, and ``b.flac`` to keep the folder from looking
    unmounted once ``a.flac`` is gone."""
    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    indexer = FileIndexer(config, AsyncIndexerDb(config))
    indexer._extract_metadata = lambda _storage, path: {
        "format": "audio/flac",
        "duration": 100,
        "title": os.path.basename(path),
    }
    for name in ("a.flac", "b.flac"):
        (music / name).write_bytes(b"audio of " + name.encode())
        await indexer.process_file(str(music / name))
    return music, indexer, AsyncEmbedderDb(config)


async def _embed(embedder: AsyncEmbedderDb) -> None:
    async with aiosqlite.connect(embedder.db_path) as conn:
        await conn.execute("UPDATE tracks SET enriched = 1")
        await conn.commit()
    await embedder.schedule_new_jobs(CLAP_MODEL_VERSION)
    for job in await embedder.claim_batch("clap_audio", 10):
        await embedder.complete_clap_job(
            job["id"], job["entity_id"], AUDIO, CLAP_MODEL_VERSION
        )
    for job in await embedder.claim_batch("clap_text", 10):
        await embedder.complete_clap_text_job(
            job["id"], job["entity_id"], TEXT, CLAP_MODEL_VERSION
        )


async def _leave_and_return(music, indexer, changed: bool = False) -> str:
    """Take ``a.flac`` out of the library and bring it back, the same file
    or a changed one. Returns its track id."""
    track = music / "a.flac"
    away = music.parent / "away.flac"
    os.rename(track, away)
    assert (await indexer.cleanup_stale_tracks())["tracks"] == 1
    os.rename(away, track)
    if changed:
        track.write_bytes(b"a different recording")
    await indexer.process_file(str(track))
    return (await indexer.db_manager.get_track_by_path(str(track)))["id"]


async def _jobs(embedder: AsyncEmbedderDb, track_id: str) -> dict[str, str]:
    async with aiosqlite.connect(embedder.db_path) as conn:
        cursor = await conn.execute(
            "SELECT stage, status FROM embedding_jobs "
            "WHERE entity_id = ? AND model_version = ?",
            (track_id, CLAP_MODEL_VERSION),
        )
        return dict(await cursor.fetchall())


async def _audio_blob(embedder: AsyncEmbedderDb, track_id: str):
    async with aiosqlite.connect(embedder.db_path) as conn:
        cursor = await conn.execute(
            "SELECT embedding_clap_audio FROM tracks WHERE id = ?", (track_id,)
        )
        return (await cursor.fetchone())[0]


@pytest.mark.asyncio
async def test_an_unchanged_file_comes_back_with_its_audio_embedding(library):
    music, indexer, embedder = library
    await _embed(embedder)

    track_id = await _leave_and_return(music, indexer)

    assert await embedder.restore_snapshot(CLAP_MODEL_VERSION) == 1
    await embedder.schedule_new_jobs(CLAP_MODEL_VERSION)
    assert await _audio_blob(embedder, track_id) == AUDIO
    assert await _jobs(embedder, track_id) == {"clap_audio": "done"}
    assert not await embedder.has_pending_jobs("clap_audio")


@pytest.mark.asyncio
async def test_a_changed_file_comes_back_to_be_embedded_again(library):
    music, indexer, embedder = library
    await _embed(embedder)

    track_id = await _leave_and_return(music, indexer, changed=True)

    assert await embedder.restore_snapshot(CLAP_MODEL_VERSION) == 0
    await embedder.schedule_new_jobs(CLAP_MODEL_VERSION)
    assert await _audio_blob(embedder, track_id) is None
    assert await _jobs(embedder, track_id) == {"clap_audio": "pending"}


@pytest.mark.asyncio
async def test_a_file_never_embedded_comes_back_to_be_embedded(library):
    music, indexer, embedder = library
    await embedder.schedule_new_jobs(CLAP_MODEL_VERSION)
    async with aiosqlite.connect(embedder.db_path) as conn:
        await conn.execute(
            "UPDATE embedding_jobs SET status = 'failed', attempts = 3 "
            "WHERE stage = 'clap_audio'"
        )
        await conn.commit()

    track_id = await _leave_and_return(music, indexer)

    assert await embedder.restore_snapshot(CLAP_MODEL_VERSION) == 0
    await embedder.schedule_new_jobs(CLAP_MODEL_VERSION)
    assert await _jobs(embedder, track_id) == {"clap_audio": "pending"}


@pytest.mark.asyncio
async def test_metadata_is_embedded_again_once_the_returning_track_is_enriched(
    library,
):
    """The text embedding follows the metadata, which enrichment redoes for
    a returning track, so it is recomputed rather than restored."""
    music, indexer, embedder = library
    await _embed(embedder)

    track_id = await _leave_and_return(music, indexer)
    await embedder.restore_snapshot(CLAP_MODEL_VERSION)
    async with aiosqlite.connect(embedder.db_path) as conn:
        await conn.execute("UPDATE tracks SET enriched = 1 WHERE id = ?", (track_id,))
        await conn.commit()
    await embedder.schedule_new_jobs(CLAP_MODEL_VERSION)

    assert await _jobs(embedder, track_id) == {
        "clap_audio": "done",
        "clap_text": "pending",
    }


@pytest.mark.asyncio
async def test_jobs_left_done_without_an_embedding_are_forgotten(library):
    """What 5.22 left behind: a returned track with done jobs and no
    embedding. Forgetting the jobs lets scheduling queue them again."""
    music, indexer, embedder = library
    await _embed(embedder)
    b_id = (await indexer.db_manager.get_track_by_path(str(music / "b.flac")))["id"]
    async with aiosqlite.connect(embedder.db_path) as conn:
        await conn.execute(
            "UPDATE tracks SET embedding_clap_audio = NULL, embedding_clap_text = NULL "
            "WHERE id != ?",
            (b_id,),
        )
        await conn.execute(
            "INSERT INTO embedding_jobs (entity_type, entity_id, stage, status, "
            "model_version) SELECT 'track', id, 'clap_audio', 'done', ? FROM tracks "
            "WHERE id != ?",
            (CLAP_MODEL_VERSION - 1, b_id),
        )
        await conn.commit()

    assert await embedder.forget_lost_embedding_jobs(CLAP_MODEL_VERSION) == 2
    assert await embedder.forget_lost_embedding_jobs(CLAP_MODEL_VERSION) == 0

    await embedder.schedule_new_jobs(CLAP_MODEL_VERSION)
    a_id = (await indexer.db_manager.get_track_by_path(str(music / "a.flac")))["id"]
    assert await _jobs(embedder, a_id) == {"clap_audio": "pending", "clap_text": "pending"}
    assert await _jobs(embedder, b_id) == {"clap_audio": "done", "clap_text": "done"}
    async with aiosqlite.connect(embedder.db_path) as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) FROM embedding_jobs WHERE model_version = ?",
            (CLAP_MODEL_VERSION - 1,),
        )
        assert (await cursor.fetchone())[0] == 1
