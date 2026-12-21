#!/usr/bin/env python3
"""The indexer resolves a track from its tags, and from its path when the
tags do not answer.

This is the preliminary pass: by the time a scan finishes, a library of
untagged files already reads correctly, without a single network call. The
enricher then improves on it — it is no longer what makes it legible in the
first place.

Album titles are not decided here. One folder is one album, which only the
clustering pass at the end of the scan can see, so these tests run it too
wherever an album title is asserted.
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


def _write(path, tags=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    if tags:
        audio = FLAC(str(path))
        for k, v in tags.items():
            audio[k] = v
        audio.save()
    return path


async def _track(config, track_id):
    async with aiosqlite.connect(config.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(
            "SELECT t.*, ar.name AS artist_name, al.title AS album_title "
            "FROM tracks t "
            "LEFT JOIN artists ar ON ar.id = t.artist_id "
            "LEFT JOIN albums al ON al.id = t.album_id "
            "WHERE t.id = ?",
            (track_id,),
        )
        return dict(await cur.fetchone())


async def _scan(fi, music_dir, relative, tags=None):
    """Index one file the way a scan does, clustering included."""
    changes = await fi.process_file(str(_write(music_dir / relative, tags)))
    await fi.recluster()
    return changes["tracks"]


class TestLayouts:
    """The shapes a library is actually laid out in. Each keeps a real name:
    the model has no word list, so placeholders like "Artist - Album" are
    adversarial in a way no real path is."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "relative,artist,album",
        [
            ("Murder Ballads/Stagger Lee.flac",
             "Unknown Artist", "Murder Ballads"),
            ("Nick Cave/Murder Ballads/Stagger Lee.flac",
             "Nick Cave", "Murder Ballads"),
            ("Nick Cave - Murder Ballads/Stagger Lee.flac",
             "Nick Cave", "Murder Ballads"),
            (
                "Rock/Nick Cave/Murder Ballads/Stagger Lee.flac",
                "Nick Cave",
                "Murder Ballads",
            ),
        ],
        ids=["album only", "artist/album", "artist - album", "genre/artist/album"],
    )
    async def test_an_untagged_file_is_named_by_its_path(
        self, indexer, relative, artist, album
    ):
        fi, music_dir, config = indexer
        row = await _track(config, await _scan(fi, music_dir, relative))
        assert row["title"] == "Stagger Lee"
        assert row["artist_name"] == artist
        assert row["album_title"] == album

    @pytest.mark.asyncio
    async def test_a_file_at_the_root_has_only_its_own_name_to_go_on(self, indexer):
        """No directory above it names anything, so only the title survives.

        The root is a storage container, so neither the parser nor clustering
        may invent an album from its name.
        """
        fi, music_dir, config = indexer
        row = await _track(config, await _scan(fi, music_dir, "Stagger Lee.flac"))
        # And not "Stagger Lee.flac": the old fallback wrote the bare
        # basename, extension and all.
        assert row["title"] == "Stagger Lee"
        assert row["artist_name"] == "Unknown Artist"
        assert row["album_id"] == "unknown_album"


class TestTagsWin:
    @pytest.mark.asyncio
    async def test_a_tagged_file_keeps_its_tags(self, indexer):
        fi, music_dir, config = indexer
        track_id = await _scan(
            fi,
            music_dir,
            "Nick Cave/Murder Ballads/Stagger Lee.flac",
            {"title": "Stagger Lee (Live)", "artist": "Nick Cave & The Bad Seeds",
             "album": "The Abattoir Blues Tour", "tracknumber": "7"},
        )
        row = await _track(config, track_id)
        assert row["title"] == "Stagger Lee (Live)"
        assert row["artist_name"] == "Nick Cave & The Bad Seeds"
        assert row["album_title"] == "The Abattoir Blues Tour"
        assert row["track_number"] == 7

    @pytest.mark.asyncio
    async def test_a_fully_tagged_file_is_never_parsed(self, indexer, monkeypatch):
        """The model is not consulted when there is nothing left to answer."""
        fi, music_dir, _ = indexer
        import kalinka_plugin_localfiles.indexer.indexer as mod

        def _boom(*_a, **_k):  # pragma: no cover - must not run
            raise AssertionError("the path was parsed for a fully tagged file")

        monkeypatch.setattr(mod, "parse_music_path", _boom)
        await fi.process_file(
            str(_write(
                music_dir / "Nick Cave/Murder Ballads/Stagger Lee.flac",
                {"title": "Stagger Lee", "artist": "Nick Cave",
                 "album": "Murder Ballads", "tracknumber": "5", "date": "1996"},
            ))
        )

    @pytest.mark.asyncio
    async def test_one_missing_field_is_enough_to_parse(self, indexer):
        """Tagged but for the track number: the path supplies only that."""
        fi, music_dir, config = indexer
        row = await _track(config, await _scan(
            fi,
            music_dir,
            "Nick Cave/Murder Ballads/03 - Stagger Lee.flac",
            {"title": "Stagger Lee", "artist": "Nick Cave", "album": "Murder Ballads"},
        ))
        assert row["track_number"] == 3
        assert row["title"] == "Stagger Lee"


class TestNumbersAndYear:
    @pytest.mark.asyncio
    async def test_a_disc_subdirectory_supplies_the_disc_and_the_year(self, indexer):
        fi, music_dir, config = indexer
        row = await _track(config, await _scan(
            fi, music_dir,
            "Pink Floyd/1979 - The Wall/CD2/05 - Comfortably Numb.flac",
        ))
        assert row["title"] == "Comfortably Numb"
        assert row["artist_name"] == "Pink Floyd"
        assert (row["track_number"], row["disc_number"]) == (5, 2)

    @pytest.mark.asyncio
    async def test_the_year_lands_on_the_album(self, indexer):
        fi, music_dir, config = indexer
        await _scan(
            fi, music_dir,
            "Pink Floyd/1979 - The Wall/CD2/05 - Comfortably Numb.flac",
        )
        async with aiosqlite.connect(config.db_path) as conn:
            cur = await conn.execute(
                "SELECT year FROM albums WHERE id != 'unknown_album'"
            )
            assert [r[0] for r in await cur.fetchall()] == [1979]


BOX = (
    "Halden Ferry/Halden Ferry - Lantern Year (30th Anniversary Edition, "
    "Remastered) (2021) [24 Bit Hi-Res] FLAC"
)
BOX_DISCS = [
    "Disc 1 Lantern Year (Remastered 2018)",
    "Disc 2 Night Remixes (Remastered 2021)",
    "Disc 3 Day Remixes (Remastered 2021)",
    "Disc 4 B-Sides And Other Stuff (Remastered 2021)",
]
DELUXE = "Halden Ferry/Halden Ferry - Lantern Year  (Deluxe Version)"


async def _rows(config):
    async with aiosqlite.connect(config.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(
            "SELECT t.*, ar.name AS artist_name, al.title AS album_title "
            "FROM tracks t "
            "LEFT JOIN artists ar ON ar.id = t.artist_id "
            "LEFT JOIN albums al ON al.id = t.album_id "
            "ORDER BY t.file_path"
        )
        return [dict(row) for row in await cur.fetchall()]


class TestNamedDiscFolders:
    """kalinka-training#2. "Disc 2 Night Remixes (Remastered 2021)" names a
    disc of the album above it; it was read as the album, and the album
    folder as the artist."""

    @pytest.mark.asyncio
    async def test_an_untagged_file_is_filed_under_the_artist_and_album_above(
        self, indexer
    ):
        fi, music_dir, config = indexer
        row = await _track(config, await _scan(
            fi, music_dir, f"{BOX}/{BOX_DISCS[1]}/03 - Evening Song.flac"
        ))
        assert row["artist_name"] == "Halden Ferry"
        assert row["album_title"] == "Lantern Year"
        assert (row["title"], row["track_number"]) == ("Evening Song", 3)

    @pytest.mark.asyncio
    async def test_a_path_alone_never_merges_the_discs(self, indexer):
        """Untagged, every disc now reads as the same album by the same
        artist. A name the model predicted is not evidence that sibling
        folders are one release, so each keeps its own album, and with it an
        unconfirmed disc number stays unwritten."""
        fi, music_dir, config = indexer
        for folder in BOX_DISCS:
            _write(music_dir / BOX / folder / "01 - Morning Song.flac")
        _write(music_dir / DELUXE / "05 - Noon Song.flac")
        await fi.run_scan()

        rows = await _rows(config)
        assert {row["artist_name"] for row in rows} == {"Halden Ferry"}
        assert {row["album_title"] for row in rows} == {"Lantern Year"}
        assert len({row["album_id"] for row in rows}) == 5
        assert {row["disc_number"] for row in rows} == {None}

    @pytest.mark.asyncio
    async def test_tagged_discs_are_still_one_release_apart_from_the_other_edition(
        self, indexer
    ):
        fi, music_dir, config = indexer
        tags = {"artist": "Halden Ferry", "album": "Lantern Year"}
        for number, folder in enumerate(BOX_DISCS, 1):
            _write(
                music_dir / BOX / folder / "01 - Morning Song.flac",
                {**tags, "title": f"Morning Song {number}", "tracknumber": "1"},
            )
        _write(
            music_dir / DELUXE / "05 - Noon Song.flac",
            {**tags, "title": "Noon Song", "tracknumber": "5"},
        )
        await fi.run_scan()

        rows = {row["title"]: row for row in await _rows(config)}
        box = {rows[f"Morning Song {n}"]["album_id"] for n in range(1, 5)}
        assert len(box) == 1
        assert rows["Noon Song"]["album_id"] not in box
        assert [rows[f"Morning Song {n}"]["disc_number"] for n in range(1, 5)] == [
            1, 2, 3, 4,
        ]

    @pytest.mark.asyncio
    async def test_the_path_fills_only_what_the_tags_left_out(self, indexer):
        fi, music_dir, config = indexer
        row = await _track(config, await _scan(
            fi, music_dir, f"{BOX}/{BOX_DISCS[1]}/03 - Evening Song.flac",
            {"artist": "Halden Ferry Trio", "album": "Lantern Year (Live)"},
        ))
        assert row["artist_name"] == "Halden Ferry Trio"
        assert row["album_title"] == "Lantern Year (Live)"
        assert (row["title"], row["track_number"]) == ("Evening Song", 3)

    @pytest.mark.asyncio
    async def test_tags_that_disagree_with_the_path_stand(self, indexer):
        fi, music_dir, config = indexer
        row = await _track(config, await _scan(
            fi, music_dir, f"{BOX}/{BOX_DISCS[1]}/03 - Evening Song.flac",
            {"title": "Evening Song (Live)", "artist": "Halden Ferry Trio",
             "album": "Calder Hall Sessions", "tracknumber": "9",
             "discnumber": "7", "date": "1999"},
        ))
        assert row["title"] == "Evening Song (Live)"
        assert row["artist_name"] == "Halden Ferry Trio"
        assert row["album_title"] == "Calder Hall Sessions"
        assert (row["track_number"], row["disc_number"]) == (9, 7)

    @pytest.mark.asyncio
    async def test_a_library_indexed_before_the_change_is_brought_up_to_date(
        self, indexer, monkeypatch
    ):
        """A scan skips an unchanged file, so the corrected reading reaches an
        indexed library through the assembler version, not through the file."""
        import kalinka_plugin_localfiles.indexer.indexer as mod
        from kalinka_plugin_localfiles.filename_model.assembler import PathMetadata

        fi, music_dir, config = indexer
        _write(music_dir / BOX / BOX_DISCS[1] / "03 - Evening Song.flac")
        with monkeypatch.context() as before:
            before.setattr(mod, "ASSEMBLER_VERSION", 2)
            before.setattr(
                mod,
                "parse_music_path",
                lambda path, root: PathMetadata(
                    title="Evening Song", track_number=3,
                    album="Disc 2 Night Remixes", artist="Lantern Year",
                ),
            )
            await fi.run_scan()
        (row,) = await _rows(config)
        assert (row["artist_name"], row["album_title"]) == (
            "Lantern Year", "Disc 2 Night Remixes",
        )

        await fi.run_scan()

        (row,) = await _rows(config)
        assert (row["artist_name"], row["album_title"]) == (
            "Halden Ferry", "Lantern Year",
        )
        assert (row["title"], row["track_number"]) == ("Evening Song", 3)
