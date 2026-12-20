"""Scan a tagged box set over a real Samba share with KALINKA_SMB_TEST=1."""

import pytest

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
