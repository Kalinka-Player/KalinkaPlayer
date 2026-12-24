#!/usr/bin/env python3
"""Where an artist's picture comes from when no online source has one.

Most of a real library's artists had no picture: MusicBrainz was shedding
load, Deezer declined every name it lists twice, and an artist without a
picture showed as a blank. Two sources need no network at all: the
``artist.jpg`` a listener keeps in the artist's folder, read first so nothing
replaces it, and, failing every source, a mosaic of the artist's own covers.

The indexer records where the pictures are as it walks the library, and a
picture that appears, changes or goes reopens the artists it is for.
"""

from __future__ import annotations

import asyncio
import io
import sqlite3
from pathlib import Path

import pytest
from PIL import Image

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.enricher.enricher import (
    EnrichmentStatus,
    MetadataEnricher,
)
from kalinka_plugin_localfiles.enricher.enricher_db import AsyncEnricherDb
from kalinka_plugin_localfiles.enricher.enricher_plugin import TransientEnrichmentError
from kalinka_plugin_localfiles.enricher.folder_artist_plugin import (
    FOLDER_IMAGE_SUFFIX,
    FolderArtistImagePlugin,
    is_folder_image,
    named_for,
)
from kalinka_plugin_localfiles.enricher.wikidata_plugin import NAME_MATCH_SUFFIX
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.storage.base import DirEntry
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule
from kalinka_plugin_localfiles.storage.local import LocalStorage
from kalinka_plugin_localfiles.utils.artwork_store import store_decoded_image

ABBA = "artist_" + "a" * 16
OTHER = "artist_" + "b" * 16


def _image(colour=(200, 30, 40), fmt="JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(buffer, fmt)
    return buffer.getvalue()


class _Storage:
    """The local disk, or one that cannot be reached."""

    def __init__(self, reachable=True):
        self.reachable = reachable

    def for_path(self, path):
        if not self.reachable:
            return _Asleep()
        return LocalStorage()


class _Asleep:
    def stat(self, path):
        raise OSError("the NAS is asleep")

    def open(self, path):
        raise OSError("the NAS is asleep")


class _Library:
    """An artist's album files and the pictures the last scan recorded."""

    def __init__(self, paths, pictures):
        self.paths = [str(p) for p in paths]
        self.pictures = {str(k): str(v) for k, v in pictures.items()}

    async def get_artist_album_paths(self, artist_id):
        return self.paths

    async def get_artist_pictures(self, folders):
        return {f: self.pictures[f] for f in folders if f in self.pictures}

    async def forget_artist_picture(self, folder):
        self.pictures.pop(folder, None)


def _plugin(tmp_path, paths, pictures, reachable=True) -> FolderArtistImagePlugin:
    config = LocalFilesConfig(
        db_path=str(tmp_path / "db.sqlite"),
        artwork_path=str(tmp_path / "artwork"),
    )
    return FolderArtistImagePlugin(
        config, _Library(paths, pictures), storage=_Storage(reachable)
    )


def _album(music, *parts):
    folder = music.joinpath(*parts)
    folder.mkdir(parents=True, exist_ok=True)
    track = folder / "01.flac"
    track.write_bytes(b"")
    return track


def _picture(folder, colour=(200, 30, 40), name="artist.jpg", fmt="JPEG"):
    path = folder / name
    path.write_bytes(_image(colour, fmt))
    return path


def _stored(tmp_path, size="large"):
    return tmp_path / "artwork" / "artist" / f"{ABBA}{FOLDER_IMAGE_SUFFIX}_{size}.jpg"


ARTIST = {"id": ABBA, "name": "ABBA"}


class TestTheArtistsOwnPicture:
    @pytest.mark.asyncio
    async def test_the_picture_in_the_artists_folder_is_read(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        picture = _picture(music / "ABBA")
        p = _plugin(tmp_path, [track], {music / "ABBA": picture})

        result = await p.enrich_artist(dict(ARTIST))

        assert result == {"updates": {"image_url": f"{ABBA}{FOLDER_IMAGE_SUFFIX}"}}
        assert _stored(tmp_path).exists()

    @pytest.mark.asyncio
    async def test_a_folder_named_otherwise_is_not_the_artists(self, tmp_path):
        """``Pop/artist.jpg`` is a genre's picture, not ABBA's."""
        music = tmp_path / "music"
        track = _album(music, "Pop", "Arrival")
        picture = _picture(music / "Pop")
        p = _plugin(tmp_path, [track], {music / "Pop": picture})

        assert await p.enrich_artist(dict(ARTIST)) is None

    @pytest.mark.asyncio
    async def test_a_name_inside_another_word_is_not_the_artists(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "Hair Metal", "Moon Safari")
        picture = _picture(music / "Hair Metal")
        p = _plugin(tmp_path, [track], {music / "Hair Metal": picture})

        assert await p.enrich_artist({"id": ABBA, "name": "Air"}) is None

    @pytest.mark.asyncio
    async def test_the_picture_beside_an_album_is_read(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "Arrival")
        picture = _picture(music / "Arrival", name="Artist.PNG", fmt="PNG")
        p = _plugin(tmp_path, [track], {music / "Arrival": picture})

        assert await p.enrich_artist(dict(ARTIST)) is not None

    @pytest.mark.asyncio
    async def test_a_disc_folder_is_seen_through(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Gold", "CD1")
        picture = _picture(music / "ABBA")
        p = _plugin(tmp_path, [track], {music / "ABBA": picture})

        assert await p.enrich_artist(dict(ARTIST)) is not None

    @pytest.mark.asyncio
    async def test_the_artists_folder_wins_over_an_album_folder(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        pictures = {
            music / "ABBA": _picture(music / "ABBA", (0, 0, 255)),
            music / "ABBA" / "Arrival": _picture(music / "ABBA" / "Arrival", (255, 0, 0)),
        }
        p = _plugin(tmp_path, [track], pictures)

        await p.enrich_artist(dict(ARTIST))

        r, g, b = Image.open(_stored(tmp_path, "small")).convert("RGB").getpixel((10, 10))
        assert b > 200 and r < 50

    @pytest.mark.asyncio
    async def test_a_file_that_is_not_a_picture_is_a_quiet_no(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        (music / "ABBA" / "artist.jpg").write_bytes(b"not an image")
        p = _plugin(tmp_path, [track], {music / "ABBA": music / "ABBA" / "artist.jpg"})

        assert await p.enrich_artist(dict(ARTIST)) is None

    @pytest.mark.asyncio
    async def test_a_picture_that_is_gone_is_forgotten(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        p = _plugin(tmp_path, [track], {music / "ABBA": music / "ABBA" / "artist.jpg"})

        assert await p.enrich_artist(dict(ARTIST)) is None
        assert p.db_manager.pictures == {}

    @pytest.mark.asyncio
    async def test_a_removed_picture_gives_way_to_other_sources(self, tmp_path):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        p = _plugin(tmp_path, [track], {})
        artist = dict(ARTIST, image_url=f"{ABBA}{FOLDER_IMAGE_SUFFIX}")

        assert await p.enrich_artist(artist) == {"updates": {"image_url": None}}

    @pytest.mark.asyncio
    async def test_a_downloaded_picture_is_left_when_the_folder_has_none(
        self, tmp_path
    ):
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        p = _plugin(tmp_path, [track], {})

        assert await p.enrich_artist(dict(ARTIST, image_url=ABBA)) is None

    @pytest.mark.asyncio
    async def test_a_picture_on_a_sleeping_share_keeps_the_artist_waiting(
        self, tmp_path
    ):
        """Reported as none, an online picture would take its place."""
        music = tmp_path / "music"
        track = _album(music, "ABBA", "Arrival")
        p = _plugin(
            tmp_path, [track], {music / "ABBA": music / "ABBA" / "artist.jpg"},
            reachable=False,
        )

        with pytest.raises(TransientEnrichmentError):
            await p.enrich_artist(dict(ARTIST))

    @pytest.mark.asyncio
    async def test_an_artist_without_albums_is_not_looked_for(self, tmp_path):
        p = _plugin(tmp_path, [], {})

        assert await p.enrich_artist(dict(ARTIST)) is None


def test_a_folder_is_named_for_an_artist_by_whole_words():
    assert named_for("/music/ABBA - Discography", "ABBA")
    assert named_for("/music/The Beatles [FLAC]", "The Beatles")
    assert not named_for("/music/Hair Metal", "Air")
    assert not named_for("/music/Abbath", "ABBA")
    assert not named_for("/music/Pop", "")


def test_a_folder_picture_is_told_from_a_downloaded_one():
    assert is_folder_image(f"{ABBA}{FOLDER_IMAGE_SUFFIX}")
    assert is_folder_image(f"{ABBA}{FOLDER_IMAGE_SUFFIX}.jpg")
    assert not is_folder_image(ABBA)
    assert not is_folder_image(None)


class _Plugin:
    runs_after_resolution = False

    def __init__(self, answer):
        self.answer = answer
        self.asked = 0

    def can_enrich_artist(self):
        return True

    async def enrich_artist(self, artist):
        self.asked += 1
        return self.answer(artist) if callable(self.answer) else self.answer


class _Folder(FolderArtistImagePlugin, _Plugin):
    """The folder step, answering as told."""

    def __init__(self, answer):
        _Plugin.__init__(self, answer)

    async def enrich_artist(self, artist):
        return await _Plugin.enrich_artist(self, artist)


class _Written:
    def __init__(self):
        self.saved = {}

    async def update_artist(self, eid, data):
        self.saved.setdefault(eid, {}).update(data)

    async def record_claim(self, *_a, **_k):
        pass

    async def get_resolved_origin(self, *_a, **_k):
        return None

    async def record_resolved_origin(self, *_a, **_k):
        pass

    async def get_claims(self, *_a, **_k):
        return []


def _enricher(*plugins) -> MetadataEnricher:
    enr = MetadataEnricher.__new__(MetadataEnricher)
    enr.db_manager = _Written()
    enr.plugins = list(plugins)
    enr.entity_concurrency = 1
    enr.deferred_rows = 0
    return enr


COMPLETE = {"id": ABBA, "name": "ABBA", "mbid": "mbid-abba", "image_url": ABBA}


class TestAnArtistThatHasEveryField:
    """An artist with an id and a downloaded picture was never shown to the
    folder step: it skipped straight past every plugin."""

    @pytest.mark.asyncio
    async def test_its_folder_picture_replaces_the_downloaded_one(self):
        folder = _Folder({"updates": {"image_url": f"{ABBA}{FOLDER_IMAGE_SUFFIX}"}})
        online = _Plugin(None)
        enr = _enricher(folder, online)

        await enr._enrich_artist(dict(COMPLETE))

        assert enr.db_manager.saved[ABBA] == {
            "image_url": f"{ABBA}{FOLDER_IMAGE_SUFFIX}",
            "enriched": EnrichmentStatus.ENRICHED,
        }
        assert online.asked == 0

    @pytest.mark.asyncio
    async def test_a_removed_folder_picture_is_filled_from_online(self):
        folder = _Folder({"updates": {"image_url": None}})
        online = _Plugin({"updates": {"image_url": ABBA}})
        enr = _enricher(folder, online)

        await enr._enrich_artist(dict(COMPLETE, image_url=f"{ABBA}{FOLDER_IMAGE_SUFFIX}"))

        assert enr.db_manager.saved[ABBA]["image_url"] == ABBA
        assert online.asked == 1

    @pytest.mark.asyncio
    async def test_a_sleeping_share_keeps_it_pending(self):
        def asleep(artist):
            raise TransientEnrichmentError("asleep")

        enr = _enricher(_Folder(asleep), _Plugin(None))

        assert await enr._enrich_artist(dict(COMPLETE)) is True
        assert enr.db_manager.saved.get(ABBA, {}).get("enriched") is None

    @pytest.mark.asyncio
    async def test_a_picture_matched_by_name_is_looked_up_again_by_id(self):
        online = _Plugin({"updates": {"image_url": ABBA}})
        enr = _enricher(_Folder(None), online)

        await enr._enrich_artist(dict(COMPLETE, image_url=f"{ABBA}{NAME_MATCH_SUFFIX}"))

        assert online.asked == 1
        assert enr.db_manager.saved[ABBA]["image_url"] == ABBA


def _indexer(config) -> FileIndexer:
    indexer = FileIndexer.__new__(FileIndexer)
    indexer.db_manager = AsyncIndexerDb(config)
    indexer.storage = _Storage()
    return indexer


def _entry(path, size=10, mtime=1):
    return DirEntry(name=Path(path).name, path=str(path), is_dir=False,
                    size=size, mtime_ns=mtime)


async def _enriched(config) -> dict:
    with sqlite3.connect(config.db_path) as conn:
        return dict(conn.execute(
            "SELECT id, enriched FROM artists WHERE id != 'unknown_artist'"
        ).fetchall())


async def _settle_all(config):
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE artists SET enriched = 1")


class TestTheIndexerRecordsPictures:
    @pytest.mark.asyncio
    async def test_a_new_picture_reopens_the_artists_under_its_folder(self, config):
        await _settle_all(config)
        indexer = _indexer(config)

        reopened = await indexer._record_artist_pictures({
            "/music/ABBA": [_entry("/music/ABBA/artist.jpg")],
            "/music/Hits": [_entry("/music/Hits/01.flac")],
        })

        assert reopened == 1
        assert await _enriched(config) == {ABBA: 0, OTHER: 1}

    @pytest.mark.asyncio
    async def test_an_unchanged_picture_reopens_nothing(self, config):
        indexer = _indexer(config)
        listing = {"/music/ABBA": [_entry("/music/ABBA/artist.jpg")]}
        await indexer._record_artist_pictures(listing)
        await _settle_all(config)

        assert await indexer._record_artist_pictures(listing) == 0

    @pytest.mark.asyncio
    async def test_a_replaced_picture_reopens_them(self, config):
        indexer = _indexer(config)
        await indexer._record_artist_pictures(
            {"/music/ABBA": [_entry("/music/ABBA/artist.jpg", mtime=1)]}
        )
        await _settle_all(config)

        assert await indexer._record_artist_pictures(
            {"/music/ABBA": [_entry("/music/ABBA/artist.jpg", mtime=2)]}
        ) == 1

    @pytest.mark.asyncio
    async def test_a_removed_picture_reopens_them(self, config):
        indexer = _indexer(config)
        await indexer._record_artist_pictures(
            {"/music/ABBA": [_entry("/music/ABBA/artist.jpg")]}
        )
        await _settle_all(config)

        assert await indexer._record_artist_pictures({"/music/ABBA": []}) == 1

    @pytest.mark.asyncio
    async def test_a_folder_the_walk_did_not_reach_keeps_its_picture(self, config):
        indexer = _indexer(config)
        await indexer._record_artist_pictures(
            {"/music/ABBA": [_entry("/music/ABBA/artist.jpg")]}
        )
        await _settle_all(config)

        assert await indexer._record_artist_pictures({}) == 0
        assert await AsyncEnricherDb(config).get_artist_pictures(["/music/ABBA"]) == {
            "/music/ABBA": "/music/ABBA/artist.jpg"
        }

    @pytest.mark.asyncio
    async def test_a_removed_folder_takes_its_pictures_with_it(self, config):
        indexer = _indexer(config)
        await indexer._record_artist_pictures({
            "/music/ABBA": [_entry("/music/ABBA/artist.jpg")],
            "/music/ABBA/Arrival": [_entry("/music/ABBA/Arrival/artist.png")],
        })
        await _settle_all(config)

        reopened = await indexer._refresh_artist_pictures(set(), {"/music/ABBA"})

        assert reopened == 1
        assert await AsyncEnricherDb(config).get_artist_pictures(
            ["/music/ABBA", "/music/ABBA/Arrival"]
        ) == {}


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

        image = module._artist_get(ABBA).artist.image
        resource = image.large.split("?", 1)[0].removeprefix("/resource/")

        assert resource.startswith(f"artist-mosaic/{ABBA}/")
        path = asyncio.run(module.get_resource_path(resource))
        assert path is not None
        assert Image.open(path).size == (600, 600)

    def test_one_cover_is_shown_alone(self, config, module):
        _cover(config.artwork_path, "album", "album_0000000000000002", (255, 0, 0))

        image = module._artist_get(ABBA).artist.image

        assert image.large.startswith(
            "/resource/album/album_0000000000000002_large.jpg"
        )

    def test_an_artist_with_a_picture_keeps_it(self, config, module):
        _cover(config.artwork_path, "artist", ABBA, (9, 9, 9))
        _cover(config.artwork_path, "album", "album_0000000000000002", (255, 0, 0))
        with sqlite3.connect(config.db_path) as conn:
            conn.execute("UPDATE artists SET image_url = ? WHERE id = ?", (ABBA, ABBA))

        image = module._artist_get(ABBA).artist.image

        assert image.large.startswith(f"/resource/artist/{ABBA}_large.jpg")

    def test_an_artist_with_no_covers_at_all_has_no_image(self, config, module):
        assert module._artist_get(ABBA).artist.image is None

    def test_a_mosaic_named_for_covers_the_artist_lacks_is_not_made(
        self, config, module
    ):
        key = "-".join(["a" + "f" * 16] * 4)
        resource = f"artist-mosaic/{ABBA}/{key}_large.jpg"

        assert asyncio.run(module.get_resource_path(resource)) is None
