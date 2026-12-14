"""A track says the format its file keeps it in, wherever it is listed."""

import json
import sqlite3

import numpy as np
import pytest
import soundfile as sf
from mutagen.flac import FLAC

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.localfiles import (
    LocalFilesInputModule,
    album_id,
    track_id,
)

CUE = """PERFORMER "Band"
TITLE "Album"
FILE "Disc.flac" WAVE
  TRACK 01 AUDIO
    TITLE "One"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Two"
    INDEX 01 00:00:30
"""


async def _library(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "library.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    return config, music, FileIndexer(config, AsyncIndexerDb(config))


async def _scan(tmp_path, rate=96000, subtype="PCM_24"):
    """A one-track library; returns its config, track id and album id."""
    config, music, indexer = await _library(tmp_path)
    path = music / "Comfortably Numb.flac"
    sf.write(str(path), np.zeros(rate // 10, dtype="int32"), rate, subtype=subtype)
    audio = FLAC(str(path))
    audio.update(
        {"title": "Comfortably Numb", "artist": "Pink Floyd", "album": "The Wall"}
    )
    audio.save()
    changes = await indexer.process_file(str(path), force=True)
    return config, changes["tracks"], changes["albums"]


def _format(track):
    return (
        track.mime_type,
        track.audio_codec,
        track.sample_rate,
        track.bits_per_sample,
    )


async def _formats_shown(config, tid, aid):
    """The format on each way the track is served."""
    module = LocalFilesInputModule(config, LocalFilesInputModuleDb(config))
    item = await module.get(track_id(tid))
    [info] = await module.get_track_info([tid])
    listing = await module.browse(album_id(aid))
    return [
        _format(track) for track in (item.track, info.metadata, listing.items[0].track)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rate,subtype,bits", [(96000, "PCM_24", 24), (44100, "PCM_16", 16)]
)
async def test_an_indexed_track_says_its_format_wherever_it_is_listed(
    tmp_path, rate, subtype, bits
):
    config, tid, aid = await _scan(tmp_path, rate, subtype)

    assert (
        await _formats_shown(config, tid, aid)
        == [("audio/flac", "flac", rate, bits)] * 3
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream_info,expected",
    [
        (
            {"codec": "dsd", "sample_rate": 2822400, "bits_per_sample": 1},
            ("dsd", 2822400, 1),
        ),
        (
            {"codec": "aac", "sample_rate": 44100, "bits_per_sample": 16},
            ("aac", 44100, None),
        ),
        ({"codec": "mp3", "sample_rate": 44100}, ("mp3", 44100, None)),
        (
            {"codec": "flac", "sample_rate": 0, "bits_per_sample": 0},
            ("flac", None, None),
        ),
        ({}, (None, None, None)),
        (None, (None, None, None)),
    ],
    ids=["dsd", "lossy-with-a-depth", "lossy", "zeroes", "empty", "no-evidence"],
)
async def test_a_track_says_only_what_its_evidence_holds(
    tmp_path, stream_info, expected
):
    config, tid, aid = await _scan(tmp_path)
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("DELETE FROM track_evidence WHERE track_id = ?", (tid,))
        if stream_info is not None:
            conn.execute(
                "INSERT INTO track_evidence (track_id, stream_info) VALUES (?, ?)",
                (tid, json.dumps(stream_info)),
            )

    assert await _formats_shown(config, tid, aid) == [("audio/flac", *expected)] * 3


@pytest.mark.asyncio
async def test_a_track_cut_from_an_image_says_the_images_format(tmp_path):
    config, music, indexer = await _library(tmp_path)
    image = music / "Disc.flac"
    sf.write(str(image), np.zeros((192000, 2), dtype="int32"), 192000, subtype="PCM_24")
    (music / "Disc.cue").write_text(CUE)
    await indexer.process_file(str(image))
    ids = [row["id"] for row in await indexer.db_manager.get_all_tracks()]

    module = LocalFilesInputModule(config, LocalFilesInputModuleDb(config))
    infos = await module.get_track_info(ids)

    assert [_format(info.metadata) for info in infos] == [
        ("audio/flac", "flac", 192000, 24)
    ] * 2
