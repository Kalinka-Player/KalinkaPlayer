"""Opt-in: the purge guard over a real Samba server that lost the drive behind
its share.

KALINKA_SMB_TEST=1 .venv/bin/python -m pytest \
    packages/kalinka-plugin-localfiles/tests/test_smb_purge_guard_live.py
"""

import pytest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from samba_container import ACCOUNT, audio, free_port, only_when_enabled, samba

pytestmark = only_when_enabled


@pytest.mark.asyncio
async def test_a_share_whose_drive_did_not_mount_keeps_the_library(tmp_path):
    """The server, its name and the share's are unchanged, so is the volume
    serial Samba derives from them; only the directory behind the share is
    the bare one a drive that did not mount leaves in its place."""
    drive = tmp_path / "drive"
    for album in ("One", "Two"):
        (drive / album).mkdir(parents=True)
        for n in (1, 2):
            (drive / album / f"{n}.flac").write_bytes(audio(tmp_path, str(n), album))
    bare = tmp_path / "bare"
    bare.mkdir()
    port = free_port()
    config = LocalFilesConfig(
        music_sources=[
            dict(
                id="smb",
                kind="smb",
                location=dict(host="127.0.0.1", port=port, path="music"),
                authentication=dict(mode="account", **ACCOUNT),
            )
        ],
        db_path=str(tmp_path / "library.db"),
        artwork_path=str(tmp_path / "art"),
        daily_rescan=False,
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    db = AsyncIndexerDb(config)

    with samba(drive, port=port, hostname="musicbox"):
        await FileIndexer(config, db).run_scan()
    assert len(await db.get_all_tracks()) == 4

    with samba(bare, port=port, hostname="musicbox"):
        await FileIndexer(config, db).run_scan()
    assert len(await db.get_all_tracks()) == 4
