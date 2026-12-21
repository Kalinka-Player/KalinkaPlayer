"""Scan a box set over a real Samba share with KALINKA_SMB_TEST=1."""

import numpy as np
import pytest
import soundfile as sf

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from samba_container import ACCOUNT, audio, only_when_enabled, samba

pytestmark = only_when_enabled


@pytest.mark.asyncio
async def test_named_discs_on_a_share_keep_their_order_and_edition(tmp_path):
    music = tmp_path / "music"
    release = music / "Band" / "Record (Anniversary Edition) [24 Bit]"
    for n, name in enumerate(("Studio", "Remixes", "Live", "B-Sides"), 1):
        folder = release / f"Disc {n} {name} (Remastered)"
        folder.mkdir(parents=True)
        (folder / "01.flac").write_bytes(audio(tmp_path, name, "Record"))
    # Identical artist and album tags in a separately released edition.
    deluxe = music / "Band" / "Record (Deluxe)"
    deluxe.mkdir()
    (deluxe / "01.flac").write_bytes(audio(tmp_path, "Deluxe", "Record"))

    with samba(music) as share:
        config = LocalFilesConfig(
            music_sources=[dict(
                id="smb", kind="smb",
                location=dict(host="127.0.0.1", port=share.port, path="music"),
                authentication=dict(mode="account", **ACCOUNT),
            )],
            db_path=str(tmp_path / "library.db"),
            artwork_path=str(tmp_path / "art"),
            quiescence_seconds=0,
        )
        await init_db(config.db_path)
        db = AsyncIndexerDb(config)
        indexer = FileIndexer(config, db)
        try:
            await indexer.run_scan()
            rows = await db.get_all_tracks()
            albums = {row["title"]: row["album_id"] for row in rows}
            assert albums["Studio"] != albums["Deluxe"]
            library = LocalFilesInputModuleDb(config)
            tracks, total = library.get_album_tracks(albums["Studio"])
            assert total == 4
            assert [(t["disc_number"], t["title"]) for t in tracks] == [
                (1, "Studio"), (2, "Remixes"), (3, "Live"), (4, "B-Sides"),
            ]
            await indexer.run_scan()
            assert {row["title"]: row["album_id"] for row in await db.get_all_tracks()} == albums
        finally:
            indexer.storage.close()


@pytest.mark.asyncio
async def test_untagged_named_discs_on_a_share_are_named_by_the_folders_above(
    tmp_path,
):
    """kalinka-training#2 over the storage it was reported on: with no tags,
    a disc folder's subtitle is not the album and the album is not the
    artist. Nothing but the path says the discs belong together, so they are
    not merged."""
    silent = tmp_path / "silent.flac"
    sf.write(silent, np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    music = tmp_path / "music"
    release = music / "Halden Ferry" / (
        "Halden Ferry - Lantern Year (30th Anniversary Edition, Remastered) "
        "(2021) [24 Bit Hi-Res] FLAC"
    )
    discs = (
        "Disc 1 Lantern Year (Remastered 2018)",
        "Disc 2 Night Remixes (Remastered 2021)",
        "Disc 3 Day Remixes (Remastered 2021)",
        "Disc 4 B-Sides And Other Stuff (Remastered 2021)",
    )
    for name in discs:
        folder = release / name
        folder.mkdir(parents=True)
        (folder / "03 - Evening Song.flac").write_bytes(silent.read_bytes())

    with samba(music) as share:
        config = LocalFilesConfig(
            music_sources=[dict(
                id="smb", kind="smb",
                location=dict(host="127.0.0.1", port=share.port, path="music"),
                authentication=dict(mode="account", **ACCOUNT),
            )],
            db_path=str(tmp_path / "library.db"),
            artwork_path=str(tmp_path / "art"),
            quiescence_seconds=0,
        )
        await init_db(config.db_path)
        db = AsyncIndexerDb(config)
        indexer = FileIndexer(config, db)
        try:
            await indexer.run_scan()
            rows = await db.get_all_tracks()
            assert len(rows) == 4
            assert {(r["title"], r["track_number"]) for r in rows} == {
                ("Evening Song", 3)
            }
            assert len({r["artist_id"] for r in rows}) == 1
            artist = await db.get_artist_by_id(rows[0]["artist_id"])
            assert artist["name"] == "Halden Ferry"
            titles = set()
            for row in rows:
                titles.add((await db.get_album_by_id(row["album_id"]))["title"])
            assert titles == {"Lantern Year"}
            assert len({r["album_id"] for r in rows}) == 4
        finally:
            indexer.storage.close()
