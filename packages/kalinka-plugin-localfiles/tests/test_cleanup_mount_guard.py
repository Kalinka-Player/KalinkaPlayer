#!/usr/bin/env python3
"""The stale-track cleanup must never mistake an unmounted share for a
deleted library.

A root that is missing, unresponsive, present-but-empty (the signature of
a mountpoint with nothing mounted on it), or another folder than the one
indexed that holds none of its tracks blocks purging of the rows under it;
a root that goes offline between the sweep and the deletions is caught by
the pre-delete re-probe; and a source reporting most of its music missing at
once keeps it, without letting it hold back later removals.
"""

import os
import shutil
import time

import pytest

import kalinka_plugin_localfiles.indexer.indexer as indexer_mod
from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.storage import RootStatus
from kalinka_plugin_localfiles.storage.local import LocalStorage


def _meta(**over):
    base = {"format": "audio/mpeg", "duration": 100}
    base.update(over)
    return base


async def _index_file(fi, path, **meta):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    fi._extract_metadata = lambda _s, _p, m=meta: _meta(**m)
    await fi.process_file(str(path))


async def _index_album(fi, folder, count):
    for n in range(count):
        await _index_file(
            fi, folder / f"{n:02}.mp3", artist="A", album=folder.name, title=str(n)
        )


async def _record_storage(fi, music):
    status = await LocalStorage().probe_root(str(music))
    await fi.db_manager.set_root_signature(
        str(music), status.identity, status.folder_id
    )


def _make_indexer(tmp_path, folders):
    config = LocalFilesConfig(
        music_folders=[str(f) for f in folders],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    return FileIndexer(config, AsyncIndexerDb(config))


async def _async(value):
    return value


def _unavailable(root):
    return RootStatus(
        root=root,
        available=False,
        reason="the automounter has not mounted it",
        fs_type="autofs",
        is_network=False,
        is_autofs=True,
    )


@pytest.fixture
def fast_probe(monkeypatch):
    """Skip the automount retry window: probe once, immediately."""

    async def probe_once(self, root, deadline_s=None):
        return await self.probe_root(root)

    monkeypatch.setattr(LocalStorage, "await_root_available", probe_once)


@pytest.mark.asyncio
async def test_tracks_under_empty_root_are_kept(tmp_path, fast_probe):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")

    # The only file disappears and the root is left empty — exactly what an
    # unmounted share looks like. Nothing may be purged.
    os.remove(music / "a.mp3")
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 1


@pytest.mark.asyncio
async def test_tracks_under_missing_root_are_kept(tmp_path, fast_probe):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")

    os.remove(music / "a.mp3")
    os.rmdir(music)
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 1


@pytest.mark.asyncio
async def test_missing_file_under_live_root_is_purged(tmp_path, fast_probe):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    await _index_file(fi, music / "b.mp3", artist="B", album="BB", title="b")

    # One file gone, the root demonstrably alive (b.mp3 still there).
    os.remove(music / "a.mp3")
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 1
    paths = [t["file_path"] for t in await fi.db_manager.get_all_tracks()]
    assert paths == [str(music / "b.mp3")]


@pytest.mark.asyncio
async def test_root_going_offline_mid_sweep_blocks_the_deletes(
    tmp_path, fast_probe, monkeypatch
):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    await _index_file(fi, music / "b.mp3", artist="B", album="BB", title="b")
    os.remove(music / "a.mp3")

    # First probe (the sweep's) sees the live root; the pre-delete re-probe
    # sees the share gone. The candidate must survive.
    real_probe = LocalStorage.probe_root
    calls = {"n": 0}

    async def probe(self, root, timeout=None):
        calls["n"] += 1
        if calls["n"] >= 2:
            return _unavailable(root)
        return await real_probe(self, root)

    monkeypatch.setattr(LocalStorage, "probe_root", probe)
    removed = await fi.cleanup_stale_tracks()

    assert calls["n"] >= 2
    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 2


@pytest.mark.asyncio
async def test_out_of_config_tracks_purge_even_with_root_offline(
    tmp_path, fast_probe, monkeypatch
):
    music = tmp_path / "music"
    dropped = tmp_path / "dropped"
    fi = _make_indexer(tmp_path, [music, dropped])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    await _index_file(fi, dropped / "b.mp3", artist="B", album="BB", title="b")

    # Restart with "dropped" out of config while "music" is also offline:
    # the config-scope purge must still run, the mount guard must still hold.
    monkeypatch.setattr(
        LocalStorage,
        "probe_root",
        lambda self, root, timeout=None: _async(_unavailable(root)),
    )
    os.remove(music / "a.mp3")
    os.rmdir(music)

    fi2 = _make_indexer(tmp_path, [music])
    removed = await fi2.cleanup_stale_tracks()

    assert removed["tracks"] == 1
    paths = [t["file_path"] for t in await fi2.db_manager.get_all_tracks()]
    assert paths == [str(music / "a.mp3")]


@pytest.mark.asyncio
async def test_run_scan_records_the_mount_identity(tmp_path, fast_probe):
    music = tmp_path / "music"
    music.mkdir()
    (music / "a.mp3").write_bytes(b"x")

    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    fi._extract_metadata = lambda _s, _p: _meta(artist="A", album="AA", title="a")
    await fi.run_scan()

    signature = await fi.db_manager.get_root_signature(str(music))
    assert signature  # e.g. "tmpfs tmpfs" or "ext4 /dev/..."
    assert await fi.db_manager.get_root_folder(str(music)) == str(music.stat().st_ino)


@pytest.mark.asyncio
async def test_mount_identity_change_blocks_the_purge(tmp_path, fast_probe):
    """A static NFS mount silently unmounted: the mountpoint stats fine and
    may even hold a stray file, but the identity no longer matches what the
    library was indexed from — nothing may be purged."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    await fi.db_manager.set_root_signature(str(music), "nfs4 host:/export")

    os.remove(music / "a.mp3")
    (music / "sentinel.txt").write_bytes(b"stray")  # root non-empty, wrong fs
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 1


@pytest.mark.asyncio
async def test_empty_root_with_matching_identity_purges(tmp_path, fast_probe):
    """Deleting the last file of a genuinely local folder must still clean
    the database: the recorded identity vouches that the storage itself did
    not go anywhere."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    current = await LocalStorage().probe_root(str(music))
    await fi.db_manager.set_root_signature(str(music), current.identity)

    os.remove(music / "a.mp3")  # root is now empty, identity unchanged
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 1
    assert await fi.db_manager.get_all_tracks() == []


@pytest.mark.asyncio
async def test_failure_cache_rows_under_offline_root_are_kept(
    tmp_path, fast_probe
):
    music = tmp_path / "music"
    music.mkdir()
    (music / "keepalive.mp3").write_bytes(b"x")
    offline = tmp_path / "offline"

    fi = _make_indexer(tmp_path, [music, offline])
    await init_db(fi.db_manager.db_path)
    await fi.db_manager.record_failure(str(music / "gone.mp3"), 1, 1, "boom")
    await fi.db_manager.record_failure(str(offline / "unreachable.mp3"), 1, 1, "boom")

    await fi.cleanup_stale_tracks()

    remaining = await fi.db_manager.get_failure_paths()
    assert remaining == [str(offline / "unreachable.mp3")]


@pytest.mark.asyncio
async def test_a_root_that_will_not_say_whether_it_is_empty_keeps_its_rows(
    tmp_path, fast_probe, monkeypatch
):
    """Emptiness is asked separately from availability, so it has its own way
    of going wrong. A listing that fails is not evidence the library was
    emptied."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    await _index_file(fi, music / "b.mp3", artist="B", album="BB", title="b")

    os.remove(music / "a.mp3")

    def refuse(self, root):
        raise OSError("the share stopped answering")

    monkeypatch.setattr(LocalStorage, "is_empty", refuse)
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 2


@pytest.mark.asyncio
async def test_a_root_that_hangs_on_the_listing_keeps_its_rows(
    tmp_path, fast_probe, monkeypatch
):
    """Bounded like every other call on storage that may never answer."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    await _index_file(fi, music / "b.mp3", artist="B", album="BB", title="b")

    os.remove(music / "a.mp3")

    def hang(self, root):
        time.sleep(5)
        return False

    monkeypatch.setattr(indexer_mod, "PROBE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(LocalStorage, "is_empty", hang)
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 2


@pytest.mark.asyncio
async def test_incremental_cleanup_guards_nested_sources_too(tmp_path, fast_probe):
    music = tmp_path / "music"
    nested = music / "Other drive"
    fi = _make_indexer(tmp_path, [music, nested])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, nested / "a.mp3", artist="A", album="AA", title="a")
    await fi.db_manager.set_root_signature(str(nested), "nfs4 host:/other-drive")
    (nested / "a.mp3").unlink()
    (nested / "sentinel.txt").write_text("the unmounted directory")

    removed = await fi.cleanup_stale_tracks(affected_paths={str(music)})

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 1


@pytest.mark.asyncio
async def test_a_root_that_names_another_folder_keeps_its_rows(tmp_path, fast_probe):
    """A share whose server lost the drive behind it: the storage and the
    path are the ones indexed, but the bare directory left in the drive's
    place answers for them. Empty, it would otherwise read as a library
    deleted on purpose."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    await _record_storage(fi, music)

    recorded = await fi.db_manager.get_root_folder(str(music))
    music.rename(tmp_path / "drive")
    music.mkdir()
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 1
    assert await fi.db_manager.get_root_folder(str(music)) == recorded


@pytest.mark.asyncio
async def test_a_renumbered_folder_holding_the_library_is_taken(tmp_path, fast_probe):
    """FAT numbers a folder afresh on every mount: the music is all there,
    under a folder ID the library has not seen."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "a.mp3", artist="A", album="AA", title="a")
    await _index_file(fi, music / "b.mp3", artist="B", album="BB", title="b")
    status = await LocalStorage().probe_root(str(music))
    await fi.db_manager.set_root_signature(str(music), status.identity, "1")

    os.remove(music / "a.mp3")
    removed = await fi.cleanup_stale_tracks(affected_paths={str(music / "a.mp3")})

    assert removed["tracks"] == 1
    assert await fi.db_manager.get_root_folder(str(music)) == status.folder_id


@pytest.mark.asyncio
async def test_a_source_reporting_most_of_its_music_missing_keeps_it(
    tmp_path, fast_probe, caplog
):
    """What a share does when the drive under its server drops out: the root
    answers, and every file in a folder below it is reported missing."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_file(fi, music / "single.mp3", artist="S", album="SS", title="s")
    await _index_album(fi, music / "Album", 20)
    await fi.db_manager.record_failure(str(music / "Album" / "bad.mp3"), 1, 1, "boom")

    shutil.rmtree(music / "Album")
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 21
    assert await fi.db_manager.get_failure_paths() == [str(music / "Album" / "bad.mp3")]
    assert "reports about 20 of its 21 track(s) missing" in caplog.text


@pytest.mark.asyncio
async def test_a_source_losing_half_of_its_music_purges_it(tmp_path, fast_probe):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_album(fi, music / "Kept", 20)
    await _index_album(fi, music / "Deleted", 20)

    shutil.rmtree(music / "Deleted")
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 20
    assert len(await fi.db_manager.get_all_tracks()) == 20


@pytest.mark.asyncio
async def test_too_few_missing_tracks_to_hold_purge(tmp_path, fast_probe):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_album(fi, music / "Album", indexer_mod.HELD_REMOVAL_MIN_TRACKS - 1)
    await _record_storage(fi, music)

    shutil.rmtree(music / "Album")
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == indexer_mod.HELD_REMOVAL_MIN_TRACKS - 1
    assert await fi.db_manager.get_all_tracks() == []


@pytest.mark.asyncio
async def test_an_incremental_cleanup_weighs_the_whole_source(tmp_path, fast_probe):
    """What one notification finds missing counts against all of the source's
    tracks, not only those it names."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _index_album(fi, music / "Kept", 15)
    await _index_album(fi, music / "Deleted", 20)

    shutil.rmtree(music / "Deleted")
    removed = await fi.cleanup_stale_tracks(affected_paths={str(music / "Deleted")})

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 35


@pytest.mark.asyncio
async def test_an_outage_reported_folder_by_folder_keeps_the_library(
    tmp_path, fast_probe, caplog
):
    """Each notification names too few tracks to hold back on its own; the
    rest of the source turns out to be gone as well."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    for album in ("One", "Two", "Three"):
        await _index_album(fi, music / album, 12)
    await _record_storage(fi, music)

    for album in ("One", "Two", "Three"):
        shutil.rmtree(music / album)
    removed = await fi.cleanup_stale_tracks(affected_paths={str(music / "One")})

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_all_tracks()) == 36
    assert "reports about 36 of its 36 track(s) missing" in caplog.text


@pytest.mark.asyncio
async def test_a_folder_deleted_from_an_intact_source_is_purged_cheaply(
    tmp_path, fast_probe, monkeypatch
):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    for n in range(30):
        await _index_album(fi, music / f"{n:02}", 2)
    await _record_storage(fi, music)
    asked = []
    is_gone = LocalStorage.is_gone
    monkeypatch.setattr(
        LocalStorage, "is_gone", lambda self, path: asked.append(path) or is_gone(self, path)
    )

    shutil.rmtree(music / "00")
    removed = await fi.cleanup_stale_tracks(affected_paths={str(music / "00")})

    assert removed["tracks"] == 2
    assert len(await fi.db_manager.get_all_tracks()) == 58
    elsewhere = [path for path in asked if os.path.dirname(path) != str(music / "00")]
    assert len(elsewhere) <= indexer_mod.SPOT_CHECKED_TRACKS


async def _hold_album(fi, music, kept, deleted):
    """A source of ``kept`` + ``deleted`` tracks whose ``Deleted`` album is
    gone and held back, as more than half of it."""
    await _index_album(fi, music / "Kept", kept)
    await _index_album(fi, music / "Deleted", deleted)
    await _record_storage(fi, music)
    shutil.rmtree(music / "Deleted")
    assert (await fi.cleanup_stale_tracks())["tracks"] == 0
    assert len(await fi.db_manager.get_held_removals()) == deleted


@pytest.mark.asyncio
async def test_a_held_removal_does_not_hold_back_later_ones(tmp_path, fast_probe):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _hold_album(fi, music, kept=10, deleted=20)

    (music / "Kept" / "00.mp3").unlink()
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 1
    assert len(await fi.db_manager.get_all_tracks()) == 29
    assert len(await fi.db_manager.get_held_removals()) == 20


@pytest.mark.asyncio
async def test_later_removals_weigh_against_the_tracks_still_expected(
    tmp_path, fast_probe
):
    """Held tracks count neither as lost nor as there: the rest of the
    source dropping out is most of what it still holds."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _hold_album(fi, music, kept=25, deleted=30)

    shutil.rmtree(music / "Kept")
    removed = await fi.cleanup_stale_tracks()

    assert removed["tracks"] == 0
    assert len(await fi.db_manager.get_held_removals()) == 55


@pytest.mark.asyncio
async def test_a_held_track_whose_file_returns_is_held_no_more(tmp_path, fast_probe):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _hold_album(fi, music, kept=10, deleted=20)

    (music / "Deleted").mkdir()
    for n in range(20):
        (music / "Deleted" / f"{n:02}.mp3").write_bytes(b"x")
    await fi.cleanup_stale_tracks(affected_paths={str(music / "Deleted")})

    assert await fi.db_manager.get_held_removals() == set()
    assert len(await fi.db_manager.get_all_tracks()) == 30


@pytest.mark.asyncio
async def test_a_hold_is_shown_until_the_library_is_rebuilt(tmp_path, fast_probe):
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    await _hold_album(fi, music, kept=10, deleted=20)
    library = LocalFilesInputModuleDb(fi.config)

    assert library.held_removal_counts() == {str(music): 20}
    library.purge_all()
    assert library.held_removal_counts() == {}


@pytest.mark.asyncio
async def test_a_stale_row_elsewhere_costs_no_check_a_track(
    tmp_path, fast_probe, monkeypatch
):
    """A row whose file went unnoticed, in a folder the spot check asks
    about, must not make each later notification ask about the whole
    source."""
    music = tmp_path / "music"
    fi = _make_indexer(tmp_path, [music])
    await init_db(fi.db_manager.db_path)
    for n in range(30):
        await _index_album(fi, music / f"{n:02}", 2)
    await _record_storage(fi, music)
    (music / "00" / "00.mp3").unlink()
    asked = []
    is_gone = LocalStorage.is_gone
    monkeypatch.setattr(
        LocalStorage, "is_gone", lambda self, path: asked.append(path) or is_gone(self, path)
    )

    shutil.rmtree(music / "29")
    removed = await fi.cleanup_stale_tracks(affected_paths={str(music / "29")})

    assert str(music / "00" / "00.mp3") in asked
    assert removed["tracks"] == 2
    assert len(asked) <= 2 * 2 + indexer_mod.SPOT_CHECKED_TRACKS
