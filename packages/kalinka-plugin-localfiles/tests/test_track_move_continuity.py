#!/usr/bin/env python3
"""
A renamed or moved file keeps its identity: same track id, same
first_indexed, evidence and enrichment intact — the paths are re-pointed via
(device, inode) detection instead of delete-plus-create. A copy (old file
still present) mints a new identity.
"""

import os

import aiosqlite
import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb


@pytest_asyncio.fixture
async def indexer(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    return FileIndexer(config, AsyncIndexerDb(config)), music, config


def _flac(path, **tags):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(2205, dtype="float32"), 44100, format="FLAC")
    a = FLAC(str(path))
    for k, v in tags.items():
        a[k] = v
    a.save()


async def _row(config, sql, params=()):
    async with aiosqlite.connect(config.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        row = await (await conn.execute(sql, params)).fetchone()
        return dict(row) if row else None


async def _enrich(config, track_id):
    async with aiosqlite.connect(config.db_path) as conn:
        await conn.execute(
            "UPDATE tracks SET mbid='rec-1', enriched=1 WHERE id=?", (track_id,)
        )
        await conn.execute(
            "UPDATE track_evidence SET fingerprint='FP' WHERE track_id=?",
            (track_id,),
        )
        await conn.commit()


@pytest.mark.asyncio
async def test_rename_keeps_identity(indexer):
    fi, music, config = indexer
    old = music / "Album" / "old name.flac"
    _flac(old, title="T", artist="A", album="X")
    track_id = (await fi.process_file(str(old)))["tracks"]
    await _enrich(config, track_id)
    lf = await _row(config, "SELECT * FROM library_file WHERE file_id=?", (track_id,))
    first_indexed = lf["first_indexed"]

    new = music / "Album" / "new name.flac"
    os.rename(old, new)
    result = await fi.process_file(str(new))
    assert result is None  # unchanged content: paths re-pointed, then skipped

    t = await _row(config, "SELECT * FROM tracks WHERE id=?", (track_id,))
    assert t is not None
    assert t["file_path"] == str(new)
    assert t["mbid"] == "rec-1"                 # enrichment intact
    lf = await _row(config, "SELECT * FROM library_file WHERE file_id=?", (track_id,))
    assert lf["current_path"] == str(new)
    assert lf["first_indexed"] == first_indexed  # not re-minted
    ev = await _row(config, "SELECT * FROM track_evidence WHERE track_id=?", (track_id,))
    assert ev["fingerprint"] == "FP"             # evidence intact
    n = await _row(config, "SELECT COUNT(*) c FROM tracks")
    assert n["c"] == 1                           # no duplicate row


@pytest.mark.asyncio
async def test_move_across_folders_keeps_identity(indexer):
    fi, music, config = indexer
    old = music / "Old Folder" / "01 song.flac"
    _flac(old, title="T", artist="A", album="X")
    track_id = (await fi.process_file(str(old)))["tracks"]

    new = music / "New Folder" / "01 song.flac"
    new.parent.mkdir(parents=True)
    os.rename(old, new)
    await fi.process_file(str(new))

    t = await _row(config, "SELECT * FROM tracks WHERE id=?", (track_id,))
    assert t["file_path"] == str(new)            # same id, new location


@pytest.mark.asyncio
async def test_copy_mints_new_identity(indexer):
    fi, music, config = indexer
    a = music / "Album" / "song.flac"
    _flac(a, title="T", artist="A", album="X")
    id_a = (await fi.process_file(str(a)))["tracks"]

    b = music / "Album" / "song copy.flac"
    import shutil

    shutil.copy2(a, b)  # old path still exists -> not a move
    id_b = (await fi.process_file(str(b)))["tracks"]

    assert id_b != id_a
    n = await _row(config, "SELECT COUNT(*) c FROM tracks")
    assert n["c"] == 2


@pytest.mark.asyncio
async def test_a_file_known_at_two_paths_is_not_moved_onto_itself(indexer):
    """One share read under two spellings — a host name, then its address —
    is indexed twice while both answer: one identity per path, the same file
    underneath. Once the old spelling is gone, the file must take back the
    identity it already has at its path, not have the old one re-pointed onto
    a path that is taken.
    """
    fi, music, config = indexer
    old = music / "Album" / "song.flac"
    _flac(old, title="T", artist="A", album="X")
    await fi.process_file(str(old))
    new = music / "Also" / "song.flac"
    new.parent.mkdir()
    os.link(old, new)
    id_new = (await fi.process_file(str(new)))["tracks"]

    os.remove(old)
    async with aiosqlite.connect(config.db_path) as conn:
        await conn.execute("DELETE FROM tracks")
        await conn.commit()
    result = await fi.process_file(str(new))

    assert result["tracks"] == id_new
    t = await _row(config, "SELECT * FROM tracks WHERE id=?", (id_new,))
    assert t["file_path"] == str(new)


@pytest.mark.asyncio
async def test_a_renamed_file_that_left_returns_under_its_identity(indexer):
    """The id comes from the first path, so the one generated from the path
    the file returns at is another, and that path is still recorded."""
    fi, music, config = indexer
    old = music / "Album" / "old name.flac"
    _flac(old, title="T", artist="A", album="X")
    track_id = (await fi.process_file(str(old)))["tracks"]
    new = music / "Album" / "new name.flac"
    os.rename(old, new)
    await fi.process_file(str(new))
    before = await _row(config, "SELECT * FROM library_file")

    await fi.db_manager.delete_track(track_id)
    result = await fi.process_file(str(new))

    assert result["tracks"] == track_id
    t = await _row(config, "SELECT * FROM tracks")
    assert (t["id"], t["file_path"]) == (track_id, str(new))
    assert await _row(config, "SELECT * FROM library_file") == before


@pytest.mark.asyncio
async def test_a_file_renamed_to_the_name_of_a_removed_one_keeps_identity(indexer):
    fi, music, config = indexer
    removed = music / "Album" / "song.flac"
    _flac(removed, title="Old rip", artist="A", album="X")
    id_removed = (await fi.process_file(str(removed)))["tracks"]
    better = music / "Album" / "song (new rip).flac"
    _flac(better, title="New rip", artist="A", album="X")
    id_better = (await fi.process_file(str(better)))["tracks"]

    os.remove(removed)
    await fi.db_manager.delete_track(id_removed)
    os.rename(better, removed)
    await fi.process_file(str(removed))

    t = await _row(config, "SELECT * FROM tracks")
    assert (t["id"], t["file_path"]) == (id_better, str(removed))
    files = await _row(
        config, "SELECT COUNT(*) c, MAX(file_id) id, MAX(current_path) path FROM library_file"
    )
    assert files == {"c": 1, "id": id_better, "path": str(removed)}


@pytest.mark.asyncio
@pytest.mark.parametrize("renamed_one_removed", [False, True])
async def test_a_file_saved_under_a_renamed_ones_old_name_gets_its_own_identity(
    indexer, renamed_one_removed
):
    fi, music, config = indexer
    path = music / "Album" / "song.flac"
    ids = {}
    for name in ("first", "second", "third"):
        _flac(path, title=name, artist="A", album="X")
        ids[name] = (await fi.process_file(str(path)))["tracks"]
        await _enrich(config, ids[name])
        kept_at = music / "Album" / f"{name}.flac"
        os.rename(path, kept_at)
        await fi.process_file(str(kept_at))
        if renamed_one_removed:
            await fi.db_manager.delete_track(ids[name])

    assert len(set(ids.values())) == 3
    for name, track_id in ids.items():
        kept_at = str(music / "Album" / f"{name}.flac")
        file = await _row(config, "SELECT * FROM library_file WHERE file_id=?", (track_id,))
        assert file["current_path"] == kept_at
        t = await _row(config, "SELECT * FROM tracks WHERE id=?", (track_id,))
        if renamed_one_removed:
            assert t is None
        else:
            assert (t["title"], t["file_path"], t["mbid"]) == (name, kept_at, "rec-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("track_removed", [False, True])
async def test_a_renamed_file_back_at_its_first_name_changed_keeps_identity(
    indexer, track_removed
):
    """Retagged on the way back, or restored from a backup, it is not
    recognised as the file that was renamed."""
    fi, music, config = indexer
    first, second = music / "Album" / "song.flac", music / "Album" / "song2.flac"
    _flac(first, title="T", artist="A", album="X")
    track_id = (await fi.process_file(str(first)))["tracks"]
    os.rename(first, second)
    await fi.process_file(str(second))

    os.remove(second)
    if track_removed:
        await fi.db_manager.delete_track(track_id)
    _flac(first, title="T, retagged and longer", artist="A", album="X")
    result = await fi.process_file(str(first))

    assert result["tracks"] == track_id
    t = await _row(config, "SELECT * FROM tracks")
    assert (t["id"], t["file_path"]) == (track_id, str(first))
    file = await _row(config, "SELECT * FROM library_file")
    assert (file["file_id"], file["current_path"]) == (track_id, str(first))


@pytest.mark.asyncio
async def test_a_storage_without_file_identity_never_re_points_a_row(indexer):
    """Move detection needs an identity it can trust. A storage that reports
    none — a share whose server supplies no file index — must fall back to
    minting a new track rather than matching on whatever the lookup returns.

    Reported as a zero, the identity was shared by every file on the share:
    deleting one track and adding another of the same size handed the new
    file the old one's id, history and enrichment, and lost the old row.
    """
    from kalinka_plugin_localfiles.storage.base import FileStat
    from kalinka_plugin_localfiles.storage.local import LocalStorage

    fi, music, config = indexer
    first = music / "Album" / "first.flac"
    _flac(first, title="First", artist="A", album="X")

    real_stat = LocalStorage.stat

    def anonymous(self, path):
        measured = real_stat(self, path)
        return FileStat(
            size=measured.size,
            mtime_ns=measured.mtime_ns,
            is_dir=measured.is_dir,
            identity=None,
        )

    LocalStorage.stat = anonymous
    try:
        id_first = (await fi.process_file(str(first)))["tracks"]
        await _enrich(config, id_first)

        second = music / "Album" / "second.flac"
        _flac(second, title="Second", artist="A", album="X")
        os.remove(first)
        id_second = (await fi.process_file(str(second)))["tracks"]
    finally:
        LocalStorage.stat = real_stat

    assert id_second != id_first
    kept = await _row(config, "SELECT * FROM tracks WHERE id=?", (id_first,))
    assert kept["mbid"] == "rec-1"
    fresh = await _row(config, "SELECT * FROM tracks WHERE id=?", (id_second,))
    assert fresh["mbid"] is None
    assert fresh["file_path"] == str(second)


@pytest.mark.asyncio
async def test_a_file_dated_in_the_future_is_indexed_without_waiting(tmp_path):
    """The quiescence window compares a file's mtime against this clock. A
    NAS an hour ahead — or a Pi that has not reached an NTP server yet —
    produces a negative age, and subtracting it from the window made the
    indexer sleep out the whole skew, per file, forever.
    """
    import asyncio
    import time

    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=5,
    )
    await init_db(config.db_path)
    fi = FileIndexer(config, AsyncIndexerDb(config))

    path = music / "Album" / "ahead.flac"
    _flac(path, title="T", artist="A", album="X")
    ahead = time.time() + 3600
    os.utime(path, (ahead, ahead))

    started = time.monotonic()
    result = await asyncio.wait_for(fi.process_file(str(path)), 10)
    assert result is not None
    assert time.monotonic() - started < 5
