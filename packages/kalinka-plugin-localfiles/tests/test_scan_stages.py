"""A full scan reads every file, then organizes what it read.

Tracks are in the library once the files are read; filling in what their
paths say, hashing their pictures, grouping them into albums and giving the
albums their covers follow. Clients see the second half as its own stage,
and the audio embedder does not wait for it.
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
from kalinka_plugin_localfiles.filename_model.assembler import PathMetadata
from kalinka_plugin_localfiles.indexer import indexer as indexer_module
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule
from kalinka_plugin_localfiles.scan_control import ScanControl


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
async def test_the_embedder_is_woken_once_the_tracks_are_in(library, monkeypatch):
    fi, _ = library
    events = []
    monkeypatch.setattr(
        indexer_module,
        "_embedder_nudge_queue",
        SimpleNamespace(put_nowait=lambda message: events.append("nudge")),
    )

    def parse(path, root):
        events.append("parse")
        return PathMetadata(title="Song")

    monkeypatch.setattr(indexer_module, "parse_music_path", parse)
    await fi.run_scan()

    assert events[0] == "nudge" and "parse" in events
