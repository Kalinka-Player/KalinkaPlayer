"""A full scan reads every file, then organizes what it read.

Tracks are in the library once the files are read; filling in what their
paths say, hashing their pictures, grouping them into albums and giving the
albums their covers follow. Clients see the second half as its own stage.
The audio embedder waits for both halves, so the library is usable sooner.
"""

import io
from types import SimpleNamespace

import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC, Picture
from PIL import Image

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer import indexer as indexer_module
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule
from kalinka_plugin_localfiles.scan_control import IndexerBusy, ScanControl


def _cover():
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (200, 40, 40)).save(buf, "PNG")
    return buf.getvalue()


def _untagged_with_cover(path, cover):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    audio = FLAC(str(path))
    picture = Picture()
    picture.type = 3
    picture.mime = "image/png"
    picture.data = cover
    audio.add_picture(picture)
    audio.save()


@pytest_asyncio.fixture
async def library(tmp_path, monkeypatch):
    music = tmp_path / "music"
    cover = _cover()
    for n in (1, 2):
        _untagged_with_cover(music / "Artist" / "Album" / f"0{n} Song.flac", cover)
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "library.db"),
        artwork_path=str(tmp_path / "art"),
        quiescence_seconds=0,
        enricher={"enabled": False},
        ai_search={"enabled": False},
    )
    await init_db(config.db_path)
    control = ScanControl()
    control.available.set()
    control.scanning.set()
    module = LocalFilesInputModule(
        config, LocalFilesInputModuleDb(config), scan_control=control
    )
    monkeypatch.setattr(module, "_librarian_alive", lambda: True)
    return FileIndexer(config, AsyncIndexerDb(config)), module


@pytest.mark.asyncio
async def test_organizing_counts_what_is_left_once_the_files_are_read(
    library, monkeypatch
):
    """Two paths to fill and one picture they share, then the grouping and
    the covers."""
    fi, module = library
    fill = fi._fill_from_paths
    seen = []

    async def look_then_fill(*args, **kwargs):
        if not seen:
            seen.append(await module.get_indexer_status())
        return await fill(*args, **kwargs)

    monkeypatch.setattr(fi, "_fill_from_paths", look_then_fill)
    await fi.run_scan()

    (status,) = seen
    assert status["indexing"]["pending"] == 0
    assert (status["organizing"]["total"], status["organizing"]["pending"]) == (5, 5)
    assert (await module.get_indexer_status())["organizing"]["total"] == 0


@pytest.mark.asyncio
async def test_the_embedder_is_woken_once_the_files_are_organized(
    library, monkeypatch
):
    fi, _ = library
    events = []
    monkeypatch.setattr(
        indexer_module,
        "_embedder_nudge_queue",
        SimpleNamespace(put_nowait=lambda message: events.append("nudge")),
    )
    sweep = fi._sweep_artwork

    async def sweep_then_note():
        await sweep()
        events.append("organized")

    monkeypatch.setattr(fi, "_sweep_artwork", sweep_then_note)
    await fi.run_scan()

    assert events == ["organized", "nudge"]


@pytest.mark.asyncio
async def test_the_indexer_is_busy_from_the_first_file_read_to_the_last_cover(
    library, monkeypatch
):
    """Not while it waits on storage to list the folders."""
    fi, _ = library
    fi._busy = busy = IndexerBusy()
    seen = []
    for stage in ("_audio_files_by_folder", "_index_files", "_decide_covers"):
        work = getattr(fi, stage)

        async def noted(*args, work=work, **kwargs):
            seen.append(busy.is_held())
            return await work(*args, **kwargs)

        monkeypatch.setattr(fi, stage, noted)

    await fi.run_scan()

    assert seen == [False, True, True] and not busy.is_held()


@pytest.mark.asyncio
async def test_a_failed_scan_leaves_the_indexer_idle(library, monkeypatch):
    fi, _ = library
    fi._busy = busy = IndexerBusy()

    async def fail():
        raise OSError("the disk went away")

    monkeypatch.setattr(fi, "_run_scan", fail)
    with pytest.raises(OSError):
        await fi.run_scan()

    assert not busy.is_held()


@pytest.mark.asyncio
async def test_a_watched_batch_keeps_the_indexer_busy(library, monkeypatch):
    fi, _ = library
    fi._busy = busy = IndexerBusy()
    seen = []

    async def apply(changes):
        seen.append(busy.is_held())

    monkeypatch.setattr(fi, "_apply_changes", apply)
    await fi.handle_incremental_changes({("file_written", "/music/a.flac")})

    assert seen == [True] and not busy.is_held()


def _organizing_states(fi, monkeypatch):
    states = []
    organized = fi._organized

    async def recorded(units):
        await organized(units)
        states.append(tuple(fi._organizing))

    monkeypatch.setattr(fi, "_organized", recorded)
    return states


async def _read_without_organizing(fi):
    """Index the files as the first half of a scan does, and stop there."""
    music = fi.music_folders[0]
    fi._batch_fills_paths = True
    for n in (1, 2):
        await fi.process_file(f"{music}/Artist/Album/0{n} Song.flac")
    fi._batch_fills_paths = False


@pytest.mark.asyncio
async def test_organizing_ends_with_all_of_it_done(library, monkeypatch):
    fi, _ = library
    states = _organizing_states(fi, monkeypatch)

    await fi.run_scan()

    assert states[-1] == (5, 5)


@pytest.mark.asyncio
async def test_what_lies_under_an_unreachable_folder_is_not_counted(library):
    fi, _ = library
    await _read_without_organizing(fi)

    await fi._begin_organizing([])
    assert fi._organizing == [2, 0]
    await fi._begin_organizing(fi.music_folders)
    assert fi._organizing == [5, 0]


@pytest.mark.asyncio
async def test_a_new_filename_model_s_refill_is_counted(library, monkeypatch):
    fi, _ = library
    await fi.run_scan()
    monkeypatch.setattr(indexer_module, "_filename_model_identity", lambda: "newer")
    states = _organizing_states(fi, monkeypatch)

    await fi.run_scan()

    assert states[0][0] == 4 and states[-1] == (4, 4)


@pytest.mark.asyncio
async def test_a_picture_no_file_can_be_read_for_is_tried_once_a_scan(
    library, monkeypatch
):
    fi, _ = library
    tried = []

    def unreadable(digest, paths):
        tried.append(digest)
        return False, None

    monkeypatch.setattr(fi, "_hash_cover", unreadable)

    await fi.run_scan()

    assert len(tried) == 1
