#!/usr/bin/env python3
"""Where an artist's picture comes from when no online source has one.

Most of a real library's artists had no picture: MusicBrainz was shedding
load, Deezer declined every name it lists twice, and an artist without a
picture showed as a blank. Two sources need no network at all: the
``artist.jpg`` a listener keeps in the artist's folder, read first so nothing
replaces it, and, failing every source, a mosaic of the artist's own covers.
"""

from __future__ import annotations

import asyncio
import io
import sqlite3

import pytest
from PIL import Image

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.enricher.enricher_db import AsyncEnricherDb
from kalinka_plugin_localfiles.enricher.folder_artist_plugin import (
    FOLDER_IMAGE_SUFFIX,
    FolderArtistImagePlugin,
    is_folder_image,
)
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule
from kalinka_plugin_localfiles.storage.local import LocalStorage
from kalinka_plugin_localfiles.storage.locator import root_of
from kalinka_plugin_localfiles.utils.artwork_store import store_decoded_image

ABBA = "artist_" + "a" * 16
OTHER = "artist_" + "b" * 16


def _image(colour=(200, 30, 40), fmt="JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(buffer, fmt)
    return buffer.getvalue()


class _Storage:
    """The library's one root on the local disk."""

    def __init__(self, root):
        self.root = str(root)

    def canonical_roots(self, locations):
        return [self.root]

    def root_of(self, path, roots):
        return root_of(path, roots)

    def for_path(self, path):
        return LocalStorage()


class _Paths:
    def __init__(self, paths):
        self.paths = [str(p) for p in paths]

    async def get_artist_album_paths(self, artist_id):
        return self.paths


def _plugin(tmp_path, music, paths) -> FolderArtistImagePlugin:
    config = LocalFilesConfig(
        db_path=str(tmp_path / "db.sqlite"),
        artwork_path=str(tmp_path / "artwork"),
    )
    return FolderArtistImagePlugin(config, _Paths(paths), storage=_Storage(music))


def _album(music, *parts):
    folder = music.joinpath(*parts)
    folder.mkdir(parents=True, exist_ok=True)
    track = folder / "01.flac"
    track.write_bytes(b"")
    return track


ARTIST = {"id": ABBA, "name": "ABBA"}


class TestTheArtistsOwnPicture:
    @pytest.mark.asyncio
    async def test_artist_jpg_in_the_artists_folder_is_read(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        (music / "ABBA" / "artist.jpg").write_bytes(_image())
        p = _plugin(tmp_path, music, [track])

        result = await p.enrich_artist(dict(ARTIST))

        assert result == {"updates": {"image_url": f"{ABBA}{FOLDER_IMAGE_SUFFIX}"}}
        stored = tmp_path / "artwork" / "artist" / f"{ABBA}{FOLDER_IMAGE_SUFFIX}_large.jpg"
        assert stored.exists()

    @pytest.mark.asyncio
    async def test_a_folder_named_otherwise_is_not_the_artists(self, tmp_path):
        """``Pop/artist.jpg`` is a genre's picture, not ABBA's."""
        music = tmp_path / "music"
        track = _album(music, "Pop", "Arrival")
        (music / "Pop" / "artist.jpg").write_bytes(_image())
        p = _plugin(tmp_path, music, [track])

        assert await p.enrich_artist(dict(ARTIST)) is None

    @pytest.mark.asyncio
    async def test_a_folder_named_for_the_artist_with_more_words_counts(
        self, tmp_path
    ):
        music = tmp_path / "music"
        track = _album(music, "ABBA - Discography", "Arrival")
        (music / "ABBA - Discography" / "Artist.PNG").write_bytes(_image(fmt="PNG"))
        p = _plugin(tmp_path, music, [track])

        assert await p.enrich_artist(dict(ARTIST)) is not None

    @pytest.mark.asyncio
    async def test_artist_jpg_beside_the_album_is_read(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "Arrival")
        (music / "Arrival" / "artist.jpg").write_bytes(_image())
        p = _plugin(tmp_path, music, [track])

        assert await p.enrich_artist(dict(ARTIST)) is not None

    @pytest.mark.asyncio
    async def test_a_disc_folder_is_seen_through(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Gold", "CD1")
        (music / "ABBA" / "artist.jpg").write_bytes(_image())
        p = _plugin(tmp_path, music, [track])

        assert await p.enrich_artist(dict(ARTIST)) is not None

    @pytest.mark.asyncio
    async def test_nothing_above_the_library_is_read(self, tmp_path):
        """A root that is itself one album: its parent is not the library's."""
        abba = tmp_path / "ABBA"
        music = abba / "Arrival"
        music.mkdir(parents=True)
        (music / "01.flac").write_bytes(b"")
        (abba / "artist.jpg").write_bytes(_image())
        p = _plugin(tmp_path, music, [music / "01.flac"])

        assert await p.enrich_artist(dict(ARTIST)) is None

    @pytest.mark.asyncio
    async def test_the_artists_folder_wins_over_an_album_folder(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        (music / "ABBA" / "artist.jpg").write_bytes(_image((0, 0, 255)))
        (music / "ABBA" / "Arrival" / "artist.jpg").write_bytes(_image((255, 0, 0)))
        p = _plugin(tmp_path, music, [track])

        await p.enrich_artist(dict(ARTIST))

        stored = Image.open(
            tmp_path / "artwork" / "artist" / f"{ABBA}{FOLDER_IMAGE_SUFFIX}_small.jpg"
        ).convert("RGB")
        r, g, b = stored.getpixel((10, 10))
        assert b > 200 and r < 50

    @pytest.mark.asyncio
    async def test_a_file_that_is_not_a_picture_is_a_quiet_no(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        (music / "ABBA" / "artist.jpg").write_bytes(b"not an image")
        p = _plugin(tmp_path, music, [track])

        assert await p.enrich_artist(dict(ARTIST)) is None

    @pytest.mark.asyncio
    async def test_an_unreadable_folder_is_a_quiet_no(self, tmp_path):
        music = tmp_path / "music"
        p = _plugin(tmp_path, music, [music / "ABBA" / "Gone" / "01.flac"])

        assert await p.enrich_artist(dict(ARTIST)) is None

    @pytest.mark.asyncio
    async def test_an_artist_without_albums_is_not_looked_for(self, tmp_path):
        p = _plugin(tmp_path, tmp_path, [])

        assert await p.enrich_artist(dict(ARTIST)) is None


def test_a_folder_picture_is_told_from_a_downloaded_one():
    assert is_folder_image(f"{ABBA}{FOLDER_IMAGE_SUFFIX}")
    assert is_folder_image(f"{ABBA}{FOLDER_IMAGE_SUFFIX}.jpg")
    assert not is_folder_image(ABBA)
    assert not is_folder_image(None)


def _seed(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO artists (id, name) VALUES (?, ?)",
            [(ABBA, "ABBA"), (OTHER, "Various")],
        )
        conn.executemany(
            "INSERT INTO albums (id, title, artist_id, year, image_url,"
            " image_generated) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("album_0000000000000001", "Voulez-Vous", ABBA, 1979,
                 "album_0000000000000001.jpg", 0),
                ("album_0000000000000002", "Arrival", ABBA, 1976,
                 "album_0000000000000002", 0),
                ("album_0000000000000003", "Bootleg", ABBA, 1970,
                 "album_0000000000000003", 1),
                ("album_0000000000000004", "Hits", OTHER, 1990,
                 "album_0000000000000004", 0),
            ],
        )
        conn.executemany(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format,"
            " duration, image_url) VALUES (?, ?, ?, ?, ?, 'flac', 60, ?)",
            [
                ("t1", "Dancing Queen", "album_0000000000000002", ABBA,
                 "/music/ABBA/Arrival/01.flac", None),
                ("t2", "Chiquitita", "album_0000000000000001", ABBA,
                 "/music/ABBA/Voulez-Vous/01.flac", None),
                ("t3", "Waterloo", "album_0000000000000004", ABBA,
                 "/music/Hits/01.flac", None),
                ("t4", "Demo", "unknown_album", ABBA,
                 "/music/loose/demo.flac", "track_00000000000000f1.jpg"),
            ],
        )


@pytest.fixture
def config(tmp_path):
    cfg = LocalFilesConfig(
        db_path=str(tmp_path / "test.db"), artwork_path=str(tmp_path / "artwork")
    )
    asyncio.run(init_db(cfg.db_path))
    _seed(cfg.db_path)
    return cfg


class TestWhatTheLibraryKnows:
    @pytest.mark.asyncio
    async def test_only_the_artists_own_albums_are_looked_in(self, config):
        """A compilation's folder holds many artists, and a loose track's
        holds anything."""
        paths = await AsyncEnricherDb(config).get_artist_album_paths(ABBA)

        assert paths == [
            "/music/ABBA/Arrival/01.flac",
            "/music/ABBA/Voulez-Vous/01.flac",
        ]

    @pytest.mark.asyncio
    async def test_titles_list_albums_before_tracks(self, config):
        titles = await AsyncEnricherDb(config).get_artist_titles(ABBA)

        assert titles[:3] == ["Arrival", "Bootleg", "Voulez-Vous"]
        assert set(titles[3:]) == {"Chiquitita", "Dancing Queen", "Demo", "Waterloo"}

    def test_found_covers_come_before_drawn_ones_oldest_first(self, config):
        covers = LocalFilesInputModuleDb(config).get_artist_covers(ABBA, 8)

        assert covers == [
            ("album", "album_0000000000000002"),
            ("album", "album_0000000000000001"),
            ("album", "album_0000000000000003"),
            ("track", "track_00000000000000f1"),
        ]

    def test_an_artist_not_in_the_library_has_no_covers(self, config):
        assert LocalFilesInputModuleDb(config).get_artist_covers(
            "artist_" + "0" * 16, 8
        ) is None


class _Roots:
    def canonical_roots(self, locations):
        return ["/music"]


def _cover(artwork, kind, image_id, colour):
    store_decoded_image(Image.new("RGB", (300, 300), colour), artwork, image_id, kind)


@pytest.fixture
def module(config):
    return LocalFilesInputModule(
        config, LocalFilesInputModuleDb(config), storage_source=_Roots
    )


class TestTheMosaic:
    def test_an_artist_without_a_picture_shows_its_covers(self, config, module):
        artwork = config.artwork_path
        for index, colour in enumerate(
            [(255, 0, 0), (0, 255, 0), (0, 0, 255)], start=1
        ):
            _cover(artwork, "album", f"album_000000000000000{index}", colour)
        _cover(artwork, "track", "track_00000000000000f1", (255, 255, 0))

        image = module._get_artist_image_urls(ABBA)
        resource = image.large.split("?", 1)[0].removeprefix("/resource/")

        assert resource.startswith(f"artist-mosaic/{ABBA}/")
        path = asyncio.run(module.get_resource_path(resource))
        assert path is not None
        assert Image.open(path).size == (600, 600)

    def test_one_cover_is_shown_alone(self, config, module):
        _cover(config.artwork_path, "album", "album_0000000000000002", (255, 0, 0))

        image = module._get_artist_image_urls(ABBA)

        assert image.large.startswith(
            "/resource/album/album_0000000000000002_large.jpg"
        )

    def test_an_artist_with_a_picture_keeps_it(self, config, module):
        _cover(config.artwork_path, "artist", ABBA, (9, 9, 9))
        _cover(config.artwork_path, "album", "album_0000000000000002", (255, 0, 0))
        with sqlite3.connect(config.db_path) as conn:
            conn.execute("UPDATE artists SET image_url = ? WHERE id = ?", (ABBA, ABBA))

        image = module._get_artist_image_urls(ABBA)

        assert image.large.startswith(f"/resource/artist/{ABBA}_large.jpg")

    def test_an_artist_with_no_covers_at_all_has_no_image(self, config, module):
        assert module._get_artist_image_urls(ABBA) is None

    def test_a_mosaic_named_for_covers_the_artist_lacks_is_not_made(
        self, config, module
    ):
        key = "-".join(["a" + "f" * 16] * 4)
        resource = f"artist-mosaic/{ABBA}/{key}_large.jpg"

        assert asyncio.run(module.get_resource_path(resource)) is None
