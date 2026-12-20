#!/usr/bin/env python3
"""
Tests for Phase-1 1g/2: the recluster applier. Indexes real files, runs
recluster(), and checks album grouping, album_cluster rows, aliasing and
idempotency.
"""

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
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb


@pytest_asyncio.fixture
async def indexer(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
        folder_first_clustering=True,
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


async def _albums_of(config, track_ids):
    async with aiosqlite.connect(config.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        out = {}
        for tid in track_ids:
            row = await (await conn.execute(
                "SELECT album_id FROM tracks WHERE id=?", (tid,))).fetchone()
            out[tid] = row["album_id"] if row else None
        return out


async def _scalar(config, sql, params=()):
    async with aiosqlite.connect(config.db_path) as conn:
        return (await (await conn.execute(sql, params)).fetchone())[0]


@pytest.mark.asyncio
async def test_tag_variants_merge_into_one_album(indexer):
    fi, music, config = indexer
    # Same folder, two album-tag variants that today would be two albums.
    folder = music / "Air - Everybody Hertz"
    ids = []
    for i in range(1, 7):
        p = folder / f"{i:02d}.flac"
        _flac(p, title=f"T{i}", artist="Air", albumartist="Air",
              album="Everybody Hertz", tracknumber=str(i))
        ids.append((await fi.process_file(str(p)))["tracks"])
    for i in range(7, 11):
        p = folder / f"{i:02d}.flac"
        _flac(p, title=f"T{i}", artist="Air", albumartist="Air",
              album="Air - Everybody Hertz", tracknumber=str(i))
        ids.append((await fi.process_file(str(p)))["tracks"])

    # Before reclustering: two distinct albums (the fragmentation bug).
    assert len(set((await _albums_of(config, ids)).values())) == 2

    await fi.recluster()

    albums = await _albums_of(config, ids)
    assert len(set(albums.values())) == 1  # one album now
    # album_cluster row exists for it.
    assert await _scalar(config, "SELECT COUNT(*) FROM album_cluster") >= 1


@pytest.mark.asyncio
async def test_untagged_folder_gets_named_album(indexer):
    fi, music, config = indexer
    folder = music / "Some Bootleg"
    ids = []
    for i in range(1, 5):
        p = folder / f"{i:02d}.flac"
        _flac(p, artist="Unknown", tracknumber=str(i))  # no album tag
        ids.append((await fi.process_file(str(p)))["tracks"])

    await fi.recluster()

    albums = await _albums_of(config, ids)
    assert len(set(albums.values())) == 1
    album_id = next(iter(albums.values()))
    assert album_id != "unknown_album"
    title = await _scalar(config, "SELECT title FROM albums WHERE id=?", (album_id,))
    assert title == "Some Bootleg"


@pytest.mark.asyncio
async def test_recluster_cleans_path_artifact_title(indexer):
    fi, music, config = indexer
    folder = music / "1993. Jean Michel Jarre - Chronology (Sony 88875129492, Russia)"
    for i in range(1, 5):
        _flac(folder / f"{i}. Track {i}.flac", title=f"T{i}",
              artist="Jean Michel Jarre", albumartist="Jean Michel Jarre",
              album="Chronology (Sony 88875129492, Russia)", tracknumber=str(i))
        await fi.process_file(str(folder / f"{i}. Track {i}.flac"))

    await fi.recluster()

    title = await _scalar(
        config, "SELECT title FROM albums WHERE id IN "
        "(SELECT DISTINCT album_id FROM tracks WHERE file_path LIKE ?)",
        (f"{folder}%",))
    assert title == "Chronology"   # catalog parenthetical stripped


@pytest.mark.asyncio
async def test_recluster_idempotent(indexer):
    fi, music, config = indexer
    folder = music / "Album X"
    for i in range(1, 6):
        _flac(folder / f"{i:02d}.flac", title=f"T{i}", artist="Band",
              albumartist="Band", album="Album X", tracknumber=str(i))
        await fi.process_file(str(folder / f"{i:02d}.flac"))

    r1 = await fi.recluster()
    snapshot = await _scalar(config, "SELECT COUNT(*) FROM tracks")
    r2 = await fi.recluster()
    # Second run re-points nothing and creates no aliases (semantic no-op).
    assert r2["reassigned"] == 0
    assert r2["aliases"] == 0
    assert await _scalar(config, "SELECT COUNT(*) FROM tracks") == snapshot


@pytest.mark.asyncio
async def test_recluster_of_an_unchanged_library_writes_nothing(indexer, write_locked):
    fi, music, config = indexer
    for album in ("Album X", "Album Y"):
        folder = music / "Band" / album
        for i in range(1, 4):
            _flac(folder / f"{i:02d}.flac", title=f"T{i}", artist="Band",
                  albumartist="Band", album=album, tracknumber=str(i))
            await fi.process_file(str(folder / f"{i:02d}.flac"))
    await fi.recluster()
    generations = "SELECT COALESCE(SUM(generation), 0) FROM album_cluster"
    before = await _scalar(config, generations)

    with write_locked(config.db_path):
        again = await fi.recluster()

    assert again["reassigned"] == 0
    assert await _scalar(config, generations) == before


@pytest.mark.asyncio
async def test_descriptive_disc_folders_reunite_on_rescan(indexer):
    """An older scan made one album per disc, even with identical release tags."""
    fi, music, config = indexer
    artist = music / "The Band"
    release = artist / "Record (30th Anniversary Edition)"
    folders = (
        "Disc 1 Record (Remastered 2018)",
        "Disc 2 Club Remixes (Remastered 2021)",
        "Disc 3 Other Remixes (Remastered 2021)",
        "Disc 4 B-Sides And Demos (Remastered 2021)",
    )
    ids = []
    for disc, folder in enumerate(folders, 1):
        for track in (2, 1):
            path = release / folder / f"{track:02d}.flac"
            _flac(path, title=f"D{disc}T{track}", album=release.name,
                  artist=artist.name, albumartist=artist.name,
                  tracknumber=str(track), date="2021",
                  **({"discnumber": str(disc)} if disc % 2 else {}))
            ids.append((await fi.process_file(str(path)))["tracks"])

    old = set((await _albums_of(config, ids)).values())
    assert len(old) == 4
    db = LocalFilesInputModuleDb(config)
    for old_id in old:
        assert db.add_favorite("album", old_id, 123)
    # Independent copies can have the very same tags.
    other = artist / "Record (Deluxe Version)" / "01.flac"
    _flac(other, title="Another release", album=release.name, artist=artist.name,
          albumartist=artist.name, tracknumber="1", date="2021")
    other_id = (await fi.process_file(str(other)))["tracks"]

    await fi.run_scan()
    albums = await _albums_of(config, ids)
    assert len(set(albums.values())) == 1
    album_id = albums[ids[0]]
    assert album_id in old
    assert (await _albums_of(config, [other_id]))[other_id] != album_id
    for retired in old - {album_id}:
        assert await _scalar(config, "SELECT current_id FROM entity_id_alias WHERE old_id=?",
                             (retired,)) == album_id
        assert not await _scalar(config, "SELECT COUNT(*) FROM albums WHERE id=?", (retired,))

    assert db.favorite_ids()["album"] == [album_id]
    tracks, total = db.get_album_tracks(album_id)
    assert total == 8
    assert [t["title"] for t in tracks] == [
        f"D{disc}T{track}" for disc in range(1, 5) for track in (1, 2)
    ]
    # An individual file can be re-read after the original IDs have retired.
    await fi.process_file(str(release / folders[1] / "01.flac"), force=True)
    await fi.run_scan()
    assert await _albums_of(config, ids) == albums
    assert db.favorite_ids()["album"] == [album_id]
    assert (await fi.recluster())["reassigned"] == 0


@pytest.mark.asyncio
async def test_bare_and_named_discs_join_on_first_scan(indexer, write_locked):
    fi, music, config = indexer
    for i, folder in enumerate(("CD1", "disk-02 - Live", "Disc 3_Bonus"), 1):
        _flac(music / "Release" / folder / "01.flac", title=f"Song {i}",
              album=f"Release (Disc {i})", artist="Group", tracknumber="1",
              date="2000")

    await fi.run_scan()
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 1
    title = await _scalar(config, "SELECT title FROM albums WHERE id != 'unknown_album'")
    assert title == "Release"
    assert await _scalar(config, "SELECT COUNT(*) FROM tracks WHERE disc_number IS NULL") == 0
    folder = await _scalar(config, "SELECT primary_folder FROM album_cluster WHERE kind='multi_disc'")
    assert folder == str(music / "Release")
    with write_locked(config.db_path):
        assert (await fi.recluster())["reassigned"] == 0


@pytest.mark.asyncio
async def test_a_volume_keeps_its_title_when_a_second_disc_arrives(indexer):
    fi, music, config = indexer
    release = music / "Collection Vol. 2"
    for disc in ("Disc 1 Studio", "Disc 2 Live"):
        path = release / disc / "1.flac"
        _flac(path, title="Song", album=release.name, artist="Group", tracknumber="1")
        await fi.process_file(str(path))
        await fi.recluster()
        assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 1
        title = await _scalar(config, "SELECT title FROM albums WHERE id != 'unknown_album'")
        assert title == release.name


@pytest.mark.asyncio
@pytest.mark.parametrize("folder,other_tags", [
    ("Disc 2 Live", {"album": "Another Record"}),
    ("Disc 2 Remixes", {"album": "Record (Remastered)"}),
    ("Disc 2 Extras", {"albumartist": "Other Band"}),
    ("Disc 2 Extras", {"artist": "Other Band", "albumartist": ""}),
    ("Disc 2 Extras", {"musicbrainz_albumid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}),
    ("Disc 2 Extras", {"discnumber": "1"}),
    ("Disc 1 Copy", {}),
    ("Disc 2nd Edition", {}),
    ("CD 2021 - Reissue", {}),
    ("Disc 2 Extras", {"album": ""}),
])
async def test_a_disc_label_alone_cannot_merge_releases(indexer, folder, other_tags):
    fi, music, config = indexer
    tags = dict(album="Record", artist="Band", albumartist="Band", tracknumber="1",
                title="Song", date="2000",
                musicbrainz_albumid="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    _flac(music / "Box" / "Disc 1 Studio" / "01.flac", **tags)
    _flac(music / "Box" / folder / "01.flac", **{**tags, **other_tags})
    await fi.run_scan()
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 2
    if "discnumber" in other_tags:
        sql = "SELECT disc_number FROM tracks WHERE file_path LIKE '%Extras/%'"
        assert await _scalar(config, sql) == 1


@pytest.mark.asyncio
async def test_renumbering_a_folder_updates_only_inferred_positions(indexer):
    fi, music, config = indexer
    album = music / "Live"
    for disc in (1, 2):
        path = album / f"Disc {disc} Concert" / "01.flac"
        _flac(path, title=f"Song {disc}", artist="Band", album="Live", date="2019",
              tracknumber="1", **({"discnumber": "1"} if disc == 1 else {}))

    await fi.run_scan()
    (album / "Disc 2 Concert").rename(album / "Disc 3 Concert")
    await fi.run_scan()
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 1
    position = "SELECT disc_number FROM tracks WHERE title=?"
    assert await _scalar(config, position, ("Song 2",)) == 3

    (album / "Disc 1 Concert").rename(album / "Disc 4 Concert")
    await fi.run_scan()
    assert await _scalar(config, position, ("Song 1",)) == 1
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 2
    assert await _scalar(config, position, ("Song 2",)) is None


@pytest.mark.asyncio
async def test_distinct_numbered_volumes_are_separate_releases(indexer):
    fi, music, config = indexer
    for n in (1, 2):
        path = music / "Series" / f"Disc {n} Concert" / "01.flac"
        _flac(path, title="Song", artist="Group", album=f"Series Vol. {n}",
              tracknumber="1", date="2019")

    await fi.run_scan()
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 2


@pytest.mark.asyncio
async def test_one_disc_with_a_release_id_can_join_a_disc_without_one(indexer):
    fi, music, config = indexer
    for n in (1, 2):
        path = music / "Live" / f"Disc {n} Concert" / "01.flac"
        release = {"musicbrainz_albumid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}
        _flac(path, title="Song", artist="Group", album="Live", tracknumber="1",
              date="2019", **(release if n == 1 else {}))

    await fi.run_scan()
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 1


@pytest.mark.asyncio
async def test_a_new_tag_supersedes_an_equal_folder_guess(indexer):
    fi, music, config = indexer
    for n in (1, 2):
        path = music / "Set" / f"Disc {n} Concert" / "01.flac"
        _flac(path, title=f"Song {n}", artist="Group", album="Set", tracknumber="1")

    await fi.run_scan()
    second = music / "Set" / "Disc 2 Concert" / "01.flac"
    tags = FLAC(second)
    tags["discnumber"] = "2"
    tags.save()
    await fi.process_file(str(second), force=True)
    second.parent.rename(music / "Set" / "Disc 3 Concert")
    await fi.run_scan()
    sql = "SELECT disc_number FROM tracks WHERE title = 'Song 2'"
    assert await _scalar(config, sql) == 2
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 2


async def _execute(config, sql):
    async with aiosqlite.connect(config.db_path) as conn:
        await conn.execute(sql)
        await conn.commit()


def _box(music, **tags):
    discs = ("Disc 1 Studio", "Disc 2 Live", "Disc 3 Demos")
    for n, disc in enumerate(discs, 1):
        _flac(music / "Box" / disc / "01.flac", title=f"Song {n}", album="Record",
              artist="Band", albumartist="Band", tracknumber="1",
              **{key: value.format(n=n) for key, value in tags.items()})
    return [music / "Box" / disc / "01.flac" for disc in discs]


@pytest.mark.asyncio
async def test_discs_an_enricher_numbered_apart_reunite_on_rescan(indexer):
    """Each disc was an album of its own when its release was matched."""
    fi, music, config = indexer
    for path in _box(music):
        await fi.process_file(str(path))
    await _execute(config, "UPDATE tracks SET disc_number = 1")

    await fi.run_scan()
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 1
    discs = "SELECT group_concat(disc_number) FROM (SELECT * FROM tracks ORDER BY title)"
    assert await _scalar(config, discs) == "1,2,3"
    assert (await fi.recluster())["reassigned"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("tags,kept", [({}, 3), ({"discnumber": "{n}"}, 2)])
async def test_an_enrichers_number_cannot_split_a_joined_set(indexer, tags, kept):
    fi, music, config = indexer
    _box(music, **tags)
    await fi.run_scan()
    await _execute(config, "UPDATE tracks SET disc_number = 2 WHERE title = 'Song 3'")

    await fi.run_scan()
    assert await _scalar(config, "SELECT COUNT(DISTINCT album_id) FROM tracks") == 1
    # Only a number the folder gave is the folder's to put back.
    position = "SELECT disc_number FROM tracks WHERE title = 'Song 3'"
    assert await _scalar(config, position) == kept


@pytest.mark.asyncio
async def test_a_folder_number_another_writer_cleared_comes_back(indexer):
    fi, music, config = indexer
    _box(music)
    await fi.run_scan()
    await _execute(config, "UPDATE tracks SET disc_number = NULL WHERE title = 'Song 2'")

    await fi.run_scan()
    position = "SELECT disc_number FROM tracks WHERE title = 'Song 2'"
    assert await _scalar(config, position) == 2
