"""A large batch of new local files is read by worker processes ahead of
the scan, on a machine with cores to spare, and indexed as it would be
without them."""

import asyncio
import os
import signal
import socket
import sqlite3
import time
from contextlib import closing

import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer import indexer as indexer_module
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb


def _read_as_named(paths):
    return [("read", path) for path in paths]


def _never_answer(paths):
    time.sleep(60)


def _exit_at_once(*_):
    os._exit(0)


def _flac(path, **tags):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(2205, dtype="float32"), 44100, format="FLAC")
    audio = FLAC(str(path))
    for key, value in tags.items():
        audio[key] = value
    audio.save()
    return str(path)


@pytest_asyncio.fixture
async def library(tmp_path, monkeypatch):
    monkeypatch.setattr(indexer_module, "_FILES_WORTH_LOADING_KEYS", 0)
    music = tmp_path / "music"
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    for n in range(5):
        _flac(music / "Artist" / "Album" / f"{n:02d}.flac", title=f"T{n}", artist="A", album="B")
    return FileIndexer(config, AsyncIndexerDb(config)), music, config


def _rows(config):
    with closing(sqlite3.connect(config.db_path)) as conn:
        return sorted(conn.execute(
            "SELECT t.title, t.file_path, ar.name, al.title, e.raw_tags "
            "FROM tracks t JOIN artists ar ON ar.id = t.artist_id "
            "JOIN albums al ON al.id = t.album_id "
            "JOIN track_evidence e ON e.track_id = t.id"
        ))


def _handed_to_workers(monkeypatch):
    handed = []
    real = indexer_module.ReadAhead

    def recorded(paths, workers):
        paths = list(paths)
        handed.extend(paths)
        return real(paths, workers)

    monkeypatch.setattr(indexer_module, "ReadAhead", recorded)
    return handed


@pytest.mark.asyncio
async def test_files_read_ahead_are_indexed_as_they_would_be_without(
    library, tmp_path, monkeypatch
):
    fi, music, config = library
    monkeypatch.setattr(indexer_module, "background_workers", lambda: 3)
    handed = _handed_to_workers(monkeypatch)
    await fi.run_scan()
    ahead = _rows(config)

    other = tmp_path / "other.db"
    config_alone = config.model_copy(update={"db_path": str(other)})
    await init_db(str(other))
    monkeypatch.setattr(indexer_module, "background_workers", lambda: 1)
    await FileIndexer(config_alone, AsyncIndexerDb(config_alone)).run_scan()

    assert len(handed) == 5
    assert ahead == _rows(config_alone)


@pytest.mark.asyncio
async def test_no_workers_start_unless_two_cores_are_left_beside_the_scan(
    library, monkeypatch
):
    fi, music, config = library
    monkeypatch.setattr(indexer_module, "background_workers", lambda: 2)
    handed = _handed_to_workers(monkeypatch)
    await fi.run_scan()
    assert handed == [] and len(_rows(config)) == 5


@pytest.mark.asyncio
async def test_a_file_outside_the_music_folders_is_not_handed_to_them(
    library, tmp_path, monkeypatch
):
    fi, music, config = library
    outside = _flac(tmp_path / "elsewhere" / "secret.flac", title="S")
    os.symlink(outside, music / "Artist" / "Album" / "link.flac")
    monkeypatch.setattr(indexer_module, "background_workers", lambda: 3)
    handed = _handed_to_workers(monkeypatch)

    await fi.run_scan()

    assert str(music / "Artist" / "Album" / "link.flac") not in handed
    assert all(row[1] != str(music / "Artist" / "Album" / "link.flac") for row in _rows(config))


@pytest.mark.asyncio
async def test_only_a_few_chunks_are_read_ahead_of_the_scan(monkeypatch):
    """So a first scan never holds every file's tags at once."""
    monkeypatch.setattr(indexer_module, "_read_ahead", _read_as_named)
    monkeypatch.setattr(indexer_module, "_READ_AHEAD_CHUNK", 2)
    monkeypatch.setattr(indexer_module, "_READ_AHEAD_FILES", 4)
    listed = []

    def paths():
        for n in range(20):
            listed.append(n)
            yield f"/m/{n}.flac"

    ahead = indexer_module.ReadAhead(paths(), workers=2)
    try:
        assert len(listed) == 4
        assert await ahead.take("/m/0.flac") == ("read", "/m/0.flac")
        assert len(listed) == 4
        assert await ahead.take("/m/1.flac") == ("read", "/m/1.flac")
        assert len(listed) == 6
        assert await ahead.take("/m/5.flac") == ("read", "/m/5.flac")
        assert len(listed) == 10
    finally:
        ahead.close()


@pytest.mark.asyncio
async def test_a_worker_that_does_not_answer_leaves_its_files_to_the_scan(monkeypatch):
    monkeypatch.setattr(indexer_module, "_read_ahead", _never_answer)
    monkeypatch.setattr(indexer_module, "_READ_AHEAD_PATIENCE_S", 0.2)
    ahead = indexer_module.ReadAhead(["/m/0.flac", "/m/1.flac"], workers=2)
    try:
        assert await asyncio.wait_for(ahead.take("/m/0.flac"), 5) is None
        assert await asyncio.wait_for(ahead.take("/m/1.flac"), 1) is None
    finally:
        started = time.monotonic()
        ahead.close()
    assert time.monotonic() - started < 5


@pytest.mark.asyncio
async def test_ending_the_workers_signals_nothing_to_the_server(monkeypatch):
    """A worker inherits the server's signal handlers and wakeup descriptor:
    the signal that ends it must not reach the server's event loop."""
    monkeypatch.setattr(indexer_module, "_read_ahead", _read_as_named)
    server_end, wakeup = socket.socketpair()
    wakeup.setblocking(False)
    server_end.setblocking(False)
    previous_handler = signal.signal(signal.SIGTERM, _exit_at_once)
    previous_wakeup = signal.set_wakeup_fd(wakeup.fileno())
    try:
        ahead = indexer_module.ReadAhead(["/m/0.flac"], workers=2)
        assert await asyncio.wait_for(ahead.take("/m/0.flac"), 5) == ("read", "/m/0.flac")
        ahead.close()
        with pytest.raises(BlockingIOError):
            server_end.recv(16)
    finally:
        signal.set_wakeup_fd(previous_wakeup)
        signal.signal(signal.SIGTERM, previous_handler)
        server_end.close()
        wakeup.close()
