"""The enricher works on a snapshot of a row while the indexer goes on
changing it. Writing the whole snapshot back undid the indexer's work — a
track regrouped into another album went back, a cover the indexer had just
found was cleared — so only what enrichment changed is written."""

from __future__ import annotations

import os

import aiosqlite
import pytest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.enricher.enricher import MetadataEnricher
from kalinka_plugin_localfiles.enricher.enricher_db import AsyncEnricherDb
from kalinka_plugin_localfiles.enricher.procedural_artwork_plugin import (
    ProceduralArtworkPlugin,
)


class _FillsMbid:
    """A source that answers every row with an MBID and nothing else."""

    runs_after_resolution = False

    def can_enrich_album(self):
        return True

    def can_enrich_track(self):
        return True

    async def enrich_album(self, album):
        return {"updates": {"mbid": "release-1"}}

    async def enrich_track(self, track):
        return {"updates": {"mbid": "recording-1"}}


async def _library(tmp_path):
    cfg = LocalFilesConfig(
        db_path=str(tmp_path / "test.db"),
        artwork_path=str(tmp_path / "artwork"),
    )
    await init_db(cfg.db_path)
    async with aiosqlite.connect(cfg.db_path) as conn:
        await conn.execute("INSERT INTO artists (id, name) VALUES ('ar1', 'Air')")
        await conn.executemany(
            "INSERT INTO albums (id, title, artist_id, enriched) "
            "VALUES (?, ?, 'ar1', 0)",
            [("al1", "Moon Safari"), ("al2", "Talkie Walkie")],
        )
        await conn.execute(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, "
            "format, duration, track_number, enriched) "
            "VALUES ('t1', 'La Femme d''Argent', 'al1', 'ar1', '/1.flac', "
            "'flac', 427, 1, 0)"
        )
        await conn.commit()
    db = AsyncEnricherDb(cfg)
    enricher = MetadataEnricher(cfg, db)
    enricher.plugins = [_FillsMbid()]
    return cfg, db, enricher


async def _row(cfg, table, row_id):
    async with aiosqlite.connect(cfg.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,))
        return dict(await cursor.fetchone())


async def _execute(cfg, sql):
    async with aiosqlite.connect(cfg.db_path) as conn:
        await conn.execute(sql)
        await conn.commit()


@pytest.mark.asyncio
async def test_a_track_regrouped_meanwhile_keeps_its_new_album(tmp_path):
    cfg, db, enricher = await _library(tmp_path)
    snapshot = await _row(cfg, "tracks", "t1")
    await _execute(cfg, "UPDATE tracks SET album_id = 'al2' WHERE id = 't1'")

    await enricher._enrich_track(snapshot)

    track = await _row(cfg, "tracks", "t1")
    assert track["album_id"] == "al2"
    assert track["mbid"] == "recording-1"


@pytest.mark.asyncio
async def test_a_cover_found_meanwhile_is_not_cleared(tmp_path):
    cfg, db, enricher = await _library(tmp_path)
    snapshot = await _row(cfg, "albums", "al1")
    await _execute(
        cfg, "UPDATE albums SET image_url = 'al1.jpg', image_generated = 0 "
        "WHERE id = 'al1'"
    )

    await enricher._enrich_album(snapshot)

    album = await _row(cfg, "albums", "al1")
    assert album["image_url"] == "al1.jpg"
    assert album["mbid"] == "release-1"


@pytest.mark.asyncio
async def test_an_art_source_leaves_a_cover_found_while_it_worked(tmp_path):
    """Its decision was made on the snapshot; the files it would write
    would replace the cover the indexer just stored."""
    cfg, db, _ = await _library(tmp_path)
    snapshot = await _row(cfg, "albums", "al1")
    await _execute(
        cfg, "UPDATE albums SET image_url = 'al1.jpg', image_generated = 0 "
        "WHERE id = 'al1'"
    )

    assert await ProceduralArtworkPlugin(cfg, db).enrich_album(snapshot) is None
    assert not os.path.exists(os.path.join(cfg.artwork_path, "album", "al1_large.jpg"))


class _GeneratesWhileTheIndexerStoresARealCover:
    """A generated-art source whose album gains a real cover from the
    indexer before the enricher writes the row back."""

    runs_after_resolution = False

    def __init__(self, db_path):
        self.db_path = db_path

    def can_enrich_album(self):
        return True

    async def enrich_album(self, album):
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE albums SET image_url = 'al1.jpg', image_generated = 0 "
                "WHERE id = 'al1'"
            )
            await conn.commit()
        return {"updates": {"image_url": "al1", "image_generated": 1}}


@pytest.mark.asyncio
async def test_a_real_cover_stored_during_enrichment_is_not_flagged_generated(
    tmp_path,
):
    cfg, db, enricher = await _library(tmp_path)
    enricher.plugins = [_GeneratesWhileTheIndexerStoresARealCover(cfg.db_path)]

    await enricher._enrich_album(await _row(cfg, "albums", "al1"))

    album = await _row(cfg, "albums", "al1")
    assert (album["image_url"], album["image_generated"]) == ("al1.jpg", 0)


class _AnswersWhileTheIndexerReopensTheAlbum:
    """The album's local cover goes while a source answers for it."""

    runs_after_resolution = False

    def __init__(self, db_path):
        self.db_path = db_path

    def can_enrich_album(self):
        return True

    async def enrich_album(self, album):
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                "UPDATE albums SET image_url = NULL, enriched = 0 WHERE id = 'al1'"
            )
            await conn.commit()
        return {"updates": {"mbid": "release-1"}}


@pytest.mark.asyncio
async def test_an_album_reopened_meanwhile_is_not_closed_again(tmp_path):
    cfg, db, enricher = await _library(tmp_path)
    await _execute(
        cfg, "UPDATE albums SET image_url = 'al1.jpg', image_generated = 0 "
        "WHERE id = 'al1'"
    )
    enricher.plugins = [_AnswersWhileTheIndexerReopensTheAlbum(cfg.db_path)]

    await enricher._enrich_album(await _row(cfg, "albums", "al1"))

    album = await _row(cfg, "albums", "al1")
    assert (album["mbid"], album["enriched"]) == ("release-1", 0)


@pytest.mark.asyncio
async def test_upgrade_and_enrichment_keep_cue_track_order(tmp_path):
    cfg, db, enricher = await _library(tmp_path)
    await _execute(cfg, """UPDATE tracks SET cue_segment = '{"number":4}', track_number = 7,
                          disc_number = 2, mbid = 'wrong-recording', enriched = 1,
                          embedding_clap_audio = X'42' WHERE id = 't1'""")
    await init_db(cfg.db_path)
    repaired = await db.get_track_by_id("t1")
    assert (repaired["track_number"], repaired["mbid"], repaired["enriched"]) == (4, None, 0)

    class ExternalPosition(_FillsMbid):
        async def enrich_track(self, track):
            return {"updates": {"disc_number": 1, "track_number": 7, "mbid": "verified-recording"}}

    enricher.plugins = [ExternalPosition()]
    await enricher._enrich_track(repaired)
    await init_db(cfg.db_path)
    row = await db.get_track_by_id("t1")
    assert (row["disc_number"], row["track_number"]) == (2, 4)
    assert (row["mbid"], row["enriched"], row["embedding_clap_audio"]) == ("verified-recording", 1, b"B")


@pytest.mark.asyncio
@pytest.mark.parametrize("matched_disc,kept", [(1, (2, 1)), (2, (2, 7))])
async def test_enrichment_keeps_the_disc_a_folder_gave(tmp_path, matched_disc, kept):
    cfg, db, enricher = await _library(tmp_path)
    await _execute(cfg, "UPDATE tracks SET disc_number = 2, folder_disc_number = 2 "
                        "WHERE id = 't1'")

    class ExternalPosition(_FillsMbid):
        async def enrich_track(self, track):
            return {"updates": {"disc_number": matched_disc, "track_number": 7,
                                "mbid": "recording-1"}}

    enricher.plugins = [ExternalPosition()]
    await enricher._enrich_track(await db.get_track_by_id("t1"))
    row = await db.get_track_by_id("t1")
    assert (row["disc_number"], row["track_number"]) == kept
    assert (row["folder_disc_number"], row["mbid"]) == (2, "recording-1")
