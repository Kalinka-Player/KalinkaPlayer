#!/usr/bin/env python3
"""
Tests for Phase-0 0d: persist an embedded-art perceptual hash and a computed
chromaprint when AcoustID runs. Both land in track_evidence without
disturbing the other evidence columns.

Reading a file decodes no picture: it is named by its bytes, and the cover
pass decodes each picture once, however many tracks carry it.
"""

import io
import os
import time
from unittest.mock import patch

import aiosqlite
import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC, Picture
from PIL import Image

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.enricher.enricher_db import AsyncEnricherDb
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.utils.artwork_store import dhash_bytes, picture_digest


@pytest_asyncio.fixture
async def indexer(tmp_path):
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music_dir)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    return FileIndexer(config, AsyncIndexerDb(config)), music_dir, config


def _cover_png(color):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, "PNG")
    return buf.getvalue()


def _write_flac(path, tags, cover=None):
    sf.write(str(path), np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    audio = FLAC(str(path))
    for k, v in tags.items():
        audio[k] = v
    if cover is not None:
        pic = Picture()
        pic.type = 3
        pic.mime = "image/png"
        pic.data = cover
        audio.add_picture(pic)
    audio.save()


async def _evidence(config, track_id):
    async with aiosqlite.connect(config.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(
            "SELECT * FROM track_evidence WHERE track_id = ?", (track_id,)
        )
        row = await cur.fetchone()
        return dict(row) if row else None


def test_art_phash_is_16_hex_and_stable():
    a1 = dhash_bytes(_cover_png((120, 30, 200)))
    a2 = dhash_bytes(_cover_png((120, 30, 200)))
    assert a1 is not None and len(a1) == 16
    int(a1, 16)  # valid hex
    assert a1 == a2  # same image -> same hash
    assert dhash_bytes(b"not an image") is None


def _decodes(fi, monkeypatch):
    """The files the cover pass opens to decode a picture."""
    opened = []
    real = fi._embedded_cover

    def counted(storage, path):
        opened.append(path)
        return real(storage, path)

    monkeypatch.setattr(fi, "_embedded_cover", counted)
    return opened


def _touch(path):
    st = os.stat(path)
    os.utime(path, (st.st_atime, st.st_mtime + 10))


@pytest.mark.asyncio
async def test_indexing_names_the_picture_and_the_cover_pass_hashes_it(indexer):
    fi, music_dir, config = indexer
    path = music_dir / "01 - track.flac"
    cover = _cover_png((10, 200, 90))
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"}, cover=cover)
    changes = await fi.process_file(str(path))
    ev = await _evidence(config, changes["tracks"])
    assert ev["art_digest"] == picture_digest(cover)
    assert ev["art_phash"] is None
    assert ev["art_type"] == 3

    assert await fi._hash_new_covers([str(music_dir)]) == 1
    ev = await _evidence(config, changes["tracks"])
    assert ev["art_phash"] == dhash_bytes(cover)


@pytest.mark.asyncio
async def test_a_picture_many_tracks_carry_is_decoded_once(indexer, monkeypatch):
    fi, music_dir, config = indexer
    cover = _cover_png((30, 60, 90))
    ids = []
    for n in (1, 2, 3):
        path = music_dir / f"0{n}.flac"
        _write_flac(path, {"title": f"T{n}", "artist": "A", "album": "X"}, cover=cover)
        ids.append((await fi.process_file(str(path)))["tracks"])
    opened = _decodes(fi, monkeypatch)

    assert await fi._hash_new_covers([str(music_dir)]) == 1
    assert opened == [str(music_dir / "01.flac")]
    for track_id in ids:
        assert (await _evidence(config, track_id))["art_phash"] == dhash_bytes(cover)


@pytest.mark.asyncio
async def test_an_unchanged_picture_keeps_its_hash_when_the_file_is_read_again(
    indexer, monkeypatch
):
    fi, music_dir, config = indexer
    path = music_dir / "01.flac"
    cover = _cover_png((90, 60, 30))
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"}, cover=cover)
    track_id = (await fi.process_file(str(path)))["tracks"]
    await fi._hash_new_covers([str(music_dir)])

    audio = FLAC(str(path))
    audio["title"] = "Retitled"
    audio.save()
    _touch(path)
    await fi.process_file(str(path))
    opened = _decodes(fi, monkeypatch)

    assert await fi._hash_new_covers([str(music_dir)]) == 0
    assert opened == []
    assert (await _evidence(config, track_id))["art_phash"] == dhash_bytes(cover)


@pytest.mark.asyncio
async def test_a_picture_that_will_not_decode_leaves_no_usable_cover(
    indexer, monkeypatch
):
    """As reading the file recorded before pictures were hashed apart, and
    without trying the same bytes again on every pass."""
    fi, music_dir, config = indexer
    path = music_dir / "01.flac"
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"}, cover=b"not an image")
    track_id = (await fi.process_file(str(path)))["tracks"]

    await fi._hash_new_covers([str(music_dir)])
    ev = await _evidence(config, track_id)
    assert (ev["art_digest"], ev["art_phash"], ev["art_type"]) == (None, None, None)

    opened = _decodes(fi, monkeypatch)
    await fi._hash_new_covers([str(music_dir)])
    assert opened == []


@pytest.mark.asyncio
async def test_a_picture_no_file_could_be_read_for_waits_for_the_next_pass(
    indexer, monkeypatch
):
    fi, music_dir, config = indexer
    path = music_dir / "01.flac"
    cover = _cover_png((5, 5, 250))
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"}, cover=cover)
    track_id = (await fi.process_file(str(path)))["tracks"]

    def unreachable(storage, path):
        raise OSError("host is down")

    with monkeypatch.context() as patched:
        patched.setattr(fi, "_embedded_cover", unreachable)
        await fi._hash_new_covers([str(music_dir)])
    ev = await _evidence(config, track_id)
    assert (ev["art_digest"], ev["art_phash"]) == (picture_digest(cover), None)

    await fi._hash_new_covers([str(music_dir)])
    assert (await _evidence(config, track_id))["art_phash"] == dhash_bytes(cover)


@pytest.mark.asyncio
async def test_a_file_under_an_unavailable_root_is_not_opened(indexer, monkeypatch):
    fi, music_dir, config = indexer
    path = music_dir / "01.flac"
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"},
                cover=_cover_png((1, 2, 3)))
    track_id = (await fi.process_file(str(path)))["tracks"]
    opened = _decodes(fi, monkeypatch)

    assert await fi._hash_new_covers([]) == 0
    assert opened == []
    assert (await _evidence(config, track_id))["art_phash"] is None


@pytest.mark.asyncio
async def test_retag_without_art_clears_phash(indexer):
    """A picture missing from a file that was read is a removed picture: a
    read that fails raises before the evidence is written. A kept hash would
    have the album cover chosen from art no file has any more."""
    fi, music_dir, config = indexer
    path = music_dir / "02 - track.flac"
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"},
                cover=_cover_png((200, 10, 10)))
    changes = await fi.process_file(str(path))
    track_id = changes["tracks"]
    await fi._hash_new_covers([str(music_dir)])
    phash = (await _evidence(config, track_id))["art_phash"]
    assert phash is not None

    # Strip the picture, retag, bump mtime, reprocess.
    audio = FLAC(str(path))
    audio.clear_pictures()
    audio["album"] = "Y"
    audio.save()
    _touch(path)
    await fi.process_file(str(path))

    ev = await _evidence(config, track_id)
    assert (ev["art_digest"], ev["art_phash"], ev["art_type"]) == (None, None, None)


@pytest.mark.asyncio
async def test_save_fingerprint_upserts_without_disturbing_evidence(indexer):
    fi, music_dir, config = indexer
    path = music_dir / "03 - track.flac"
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"})
    changes = await fi.process_file(str(path))
    track_id = changes["tracks"]
    # Indexer wrote raw_tags/stream_info; the enricher now adds a fingerprint.
    before = await _evidence(config, track_id)
    assert before["raw_tags"] is not None
    assert before["fingerprint"] is None

    enr_db = AsyncEnricherDb(config)
    await enr_db.save_fingerprint(track_id, "AQADtMkYhYkYnGiOQ", 187.5, time.time())

    after = await _evidence(config, track_id)
    assert after["fingerprint"] == "AQADtMkYhYkYnGiOQ"
    assert after["fp_duration"] == 187.5
    assert after["fp_computed_at"] is not None
    assert after["raw_tags"] == before["raw_tags"]  # untouched
    assert after["art_phash"] == before["art_phash"]


@pytest.mark.asyncio
async def test_a_fingerprint_is_only_reused_for_the_file_it_was_read_from(indexer):
    fi, music_dir, config = indexer
    path = music_dir / "04 - track.flac"
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"})
    track_id = (await fi.process_file(str(path)))["tracks"]
    enr_db = AsyncEnricherDb(config)
    indexed_at = (await _evidence(config, track_id))["updated_at"]
    assert await enr_db.get_fingerprint(track_id) is None

    await enr_db.save_fingerprint(track_id, "FP", 187.5, indexed_at + 1)
    assert await enr_db.get_fingerprint(track_id) == ("FP", 187.5)

    # Replaced and indexed again, even by a clock that has gone back since.
    _write_flac(path, {"title": "Another", "artist": "A", "album": "X"})
    with patch("time.time", return_value=indexed_at - 3600):
        await fi.process_file(str(path))
    assert await enr_db.get_fingerprint(track_id) is None

    # The file was replaced while it was being read, and indexed before the
    # fingerprint of what it used to be was saved.
    indexed_at = (await _evidence(config, track_id))["updated_at"]
    await enr_db.save_fingerprint(track_id, "OLD", 187.5, indexed_at - 1)
    assert await enr_db.get_fingerprint(track_id) is None


@pytest.mark.asyncio
async def test_a_fingerprint_kept_without_its_length_is_not_reused(indexer):
    """Libraries from before the length was kept."""
    fi, music_dir, config = indexer
    path = music_dir / "05 - track.flac"
    _write_flac(path, {"title": "T", "artist": "A", "album": "X"})
    track_id = (await fi.process_file(str(path)))["tracks"]
    async with aiosqlite.connect(config.db_path) as conn:
        await conn.execute(
            "UPDATE track_evidence SET fingerprint = 'FP', "
            "fp_computed_at = updated_at + 1 WHERE track_id = ?",
            (track_id,),
        )
        await conn.commit()
    assert await AsyncEnricherDb(config).get_fingerprint(track_id) is None


@pytest.mark.asyncio
async def test_save_fingerprint_creates_row_if_absent(tmp_path):
    config = LocalFilesConfig(
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
    )
    await init_db(config.db_path)
    enr_db = AsyncEnricherDb(config)
    await enr_db.save_fingerprint("track_orphan", "FPX", 200, time.time())
    async with aiosqlite.connect(config.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(
            "SELECT * FROM track_evidence WHERE track_id='track_orphan'"
        )
        row = dict(await cur.fetchone())
    assert row["fingerprint"] == "FPX"
    assert row["raw_tags"] is None
