"""An embedding worker over a seeded library, with a CLAP stand-in that
answers at once."""

from __future__ import annotations

import asyncio
import time

import aiosqlite
import numpy as np

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.embedder.embedder import EmbeddingWorker
from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb


class FakeClap:
    _model_dir = "/fake/models"
    has_va_head = False

    def __init__(self) -> None:
        self.is_text_loaded = False
        self.is_audio_loaded = False

    def load_text(self) -> None:
        self.is_text_loaded = True

    def load_audio(self) -> None:
        self.is_audio_loaded = True

    def unload_audio(self) -> None:
        self.is_audio_loaded = False

    def remove_superseded_files(self) -> None:
        pass

    def encoder_digest(self, name: str) -> str:
        return f"{name}-weights"

    def get_text_embedding(self, _text):
        return np.ones(512, dtype="float32")

    def get_audio_embedding(self, audio, _name):
        audio.read()
        return np.ones(512, dtype="float32")


async def seeded_library(tmp_path, names, enriched=0):
    music = tmp_path / "music"
    music.mkdir()
    db_path = str(tmp_path / "library.db")
    await init_db(db_path)
    async with aiosqlite.connect(db_path) as conn:
        for name in names:
            path = music / f"{name}.flac"
            path.write_bytes(b"audio")
            await conn.execute(
                "INSERT INTO tracks (id, title, file_path, format, enriched) "
                "VALUES (?, ?, ?, 'flac', ?)",
                (name, name, str(path), enriched),
            )
        await conn.commit()
    config = LocalFilesConfig(music_folders=[str(music)], db_path=db_path)
    return config, AsyncEmbedderDb(config)


def fake_worker(config, db, indexer_busy=None) -> EmbeddingWorker:
    worker = EmbeddingWorker(config, db, indexer_busy)
    clap = FakeClap()

    def _new_clap():
        worker._clap = clap
        return clap

    worker._new_clap = _new_clap
    return worker


async def job_states(db, stage) -> dict[str, tuple[str, int]]:
    async with aiosqlite.connect(db.db_path) as conn:
        cursor = await conn.execute(
            "SELECT entity_id, status, attempts FROM embedding_jobs WHERE stage = ?",
            (stage,),
        )
        return {row[0]: (row[1], row[2]) for row in await cursor.fetchall()}


async def until_audio_settles(db, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        jobs = await job_states(db, "clap_audio")
        if jobs and all(s not in ("pending", "in_progress") for s, _ in jobs.values()):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"audio jobs never settled: {await job_states(db, 'clap_audio')}")
