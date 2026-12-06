"""An artist, release or recording a file's own tags name is looked up by
its MusicBrainz id rather than searched for, unless it is plainly another.
"""

import sqlite3
from contextlib import closing

import musicbrainzngs
import pytest
import pytest_asyncio

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.enricher.enricher_db import AsyncEnricherDb
from kalinka_plugin_localfiles.enricher.musicbrainz_plugin import TAG_ID_SCORE
from mb_stub import async_returning, make_mb_plugin

MB = "kalinka_plugin_localfiles.enricher.musicbrainz_plugin.musicbrainzngs"
ARTIST_ID = "83d91898-7763-47d7-b03b-b92132375c47"
RELEASE_ID = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"
RECORDING_ID = "0e8b6a2c-6c3c-4a9e-9b2b-1f1d1c1b1a19"


def _no_search(monkeypatch, name):
    def search(*args, **kwargs):
        raise AssertionError(f"{name} was searched")

    monkeypatch.setattr(f"{MB}.{name}", search)


def _searched(monkeypatch, name, response):
    calls = []

    def search(*args, **kwargs):
        calls.append(args)
        return response

    monkeypatch.setattr(f"{MB}.{name}", search)
    return calls


def _missing(*args, **kwargs):
    raise musicbrainzngs.ResponseError(cause=Exception("HTTP Error 404"))


def _release(title="Murder Ballads"):
    return {
        "release": {
            "id": RELEASE_ID,
            "title": title,
            "date": "1996-02-05",
            "release-group": {"id": "rg-1", "first-release-date": "1996"},
            "medium-list": [{"position": "1", "track-list": []}],
        }
    }


class TestAnArtist:
    @pytest.mark.asyncio
    async def test_the_tags_id_is_looked_up_not_searched_for(self, monkeypatch):
        plugin = make_mb_plugin()
        _no_search(monkeypatch, "search_artists")
        monkeypatch.setattr(
            f"{MB}.get_artist_by_id",
            lambda mbid, includes: {
                "artist": {"id": mbid, "name": "Nick Cave", "country": "AU"}
            },
        )

        result = await plugin.enrich_artist(
            {"id": "ar1", "name": "Nick Cave", "tag_artist_id": ARTIST_ID}
        )

        assert result["mbid"] == ARTIST_ID
        assert result["updates"]["match_score"] == TAG_ID_SCORE
        assert ("country", "AU") in {(c["field"], c["value"]) for c in result["claims"]}

    @pytest.mark.asyncio
    async def test_an_alias_is_the_same_artist(self, monkeypatch):
        plugin = make_mb_plugin()
        _no_search(monkeypatch, "search_artists")
        monkeypatch.setattr(
            f"{MB}.get_artist_by_id",
            lambda mbid, includes: {
                "artist": {
                    "id": mbid,
                    "name": "Nick Cave & The Bad Seeds",
                    "alias-list": [{"alias": "The Bad Seeds"}],
                }
            },
        )

        result = await plugin.enrich_artist(
            {"id": "ar1", "name": "The Bad Seeds", "tag_artist_id": ARTIST_ID}
        )

        assert result["mbid"] == ARTIST_ID

    @pytest.mark.asyncio
    async def test_another_artist_is_searched_for_instead(self, monkeypatch):
        plugin = make_mb_plugin()
        monkeypatch.setattr(
            f"{MB}.get_artist_by_id",
            lambda mbid, includes: {"artist": {"id": mbid, "name": "Kylie Minogue"}},
        )
        searched = _searched(monkeypatch, "search_artists", {"artist-list": []})

        await plugin.enrich_artist(
            {"id": "ar1", "name": "Nick Cave", "tag_artist_id": ARTIST_ID}
        )

        assert searched

    @pytest.mark.asyncio
    async def test_an_id_musicbrainz_does_not_have_is_searched_for(self, monkeypatch):
        plugin = make_mb_plugin()
        monkeypatch.setattr(f"{MB}.get_artist_by_id", _missing)
        searched = _searched(monkeypatch, "search_artists", {"artist-list": []})

        await plugin.enrich_artist(
            {"id": "ar1", "name": "Nick Cave", "tag_artist_id": ARTIST_ID}
        )

        assert searched


class TestARelease:
    @pytest.mark.asyncio
    async def test_the_tags_id_is_looked_up_not_searched_for(self, monkeypatch):
        plugin = make_mb_plugin()
        saved = []
        plugin.db_manager.save_release_candidates = lambda *args: async_returning(
            saved.append(args)
        )()
        _no_search(monkeypatch, "search_releases")
        monkeypatch.setattr(f"{MB}.get_release_by_id", lambda mbid, includes: _release())

        result = await plugin.enrich_album(
            {
                "id": "al1",
                "title": "Murder Ballads",
                "artist_name": "Nick Cave",
                "tag_release_id": RELEASE_ID,
            }
        )

        assert result["mbid"] == RELEASE_ID
        assert result["updates"]["match_score"] == TAG_ID_SCORE
        assert ("year", 1996) in {(c["field"], c["value"]) for c in result["claims"]}
        ((album_id, source, rows),) = saved
        assert (album_id, rows[0]["release_id"]) == ("al1", RELEASE_ID)

    @pytest.mark.asyncio
    async def test_another_release_is_searched_for_instead(self, monkeypatch):
        """Its title is another album's and its tracklist does not line up."""
        plugin = make_mb_plugin()
        monkeypatch.setattr(
            f"{MB}.get_release_by_id",
            lambda mbid, includes: _release("Greatest Hits of the 80s"),
        )
        searched = _searched(monkeypatch, "search_releases", {"release-list": []})

        await plugin.enrich_album(
            {
                "id": "al1",
                "title": "Murder Ballads",
                "artist_name": "Nick Cave",
                "tag_release_id": RELEASE_ID,
            }
        )

        assert searched

    @pytest.mark.asyncio
    async def test_an_id_musicbrainz_does_not_have_is_searched_for(self, monkeypatch):
        plugin = make_mb_plugin()
        monkeypatch.setattr(f"{MB}.get_release_by_id", _missing)
        searched = _searched(monkeypatch, "search_releases", {"release-list": []})

        await plugin.enrich_album(
            {
                "id": "al1",
                "title": "Murder Ballads",
                "artist_name": "Nick Cave",
                "tag_release_id": RELEASE_ID,
            }
        )

        assert searched


class TestARecording:
    @pytest.mark.asyncio
    async def test_the_tags_id_is_taken_without_asking(self, monkeypatch):
        plugin = make_mb_plugin()
        plugin.db_manager.get_album_by_id = async_returning({"title": "X"})
        _no_search(monkeypatch, "search_recordings")

        result = await plugin.enrich_track(
            {
                "id": "t1",
                "title": "Stagger Lee",
                "artist_name": "Nick Cave",
                "album_id": "al1",
                "tag_recording_id": RECORDING_ID,
            }
        )

        assert result["mbid"] == RECORDING_ID
        assert result["updates"]["match_score"] == TAG_ID_SCORE

    @pytest.mark.asyncio
    async def test_the_release_still_places_it(self, monkeypatch):
        plugin = make_mb_plugin()
        plugin.db_manager.get_album_by_id = async_returning({"title": "X"})
        plugin.db_manager.get_accepted_release_candidate = async_returning(
            {"coverage": 1.0, "track_map": {"t1": [1, 4, "other-recording"]}}
        )

        result = await plugin.enrich_track(
            {
                "id": "t1",
                "title": "Stagger Lee",
                "artist_name": "Nick Cave",
                "album_id": "al1",
                "tag_recording_id": RECORDING_ID,
            }
        )

        updates = result["updates"]
        assert (updates["disc_number"], updates["track_number"]) == (1, 4)
        assert updates["mbid"] == RECORDING_ID

    @pytest.mark.asyncio
    async def test_without_an_accepted_map_its_slot_on_the_release_places_it(
        self, monkeypatch
    ):
        plugin = _on_matched_release(
            [("1", "1", "Song of Joy", "other-recording"), ("2", "3", "Stagger Lee", RECORDING_ID)]
        )
        _no_search(monkeypatch, "search_recordings")

        result = await plugin.enrich_track(_stagger_lee(title="Stagger Lee (live)"))

        updates = result["updates"]
        assert (updates["disc_number"], updates["track_number"]) == (2, 3)
        assert (updates["mbid"], updates["match_score"]) == (RECORDING_ID, TAG_ID_SCORE)

    @pytest.mark.asyncio
    async def test_a_release_without_its_recording_places_it_by_title(self, monkeypatch):
        plugin = _on_matched_release(
            [("1", "1", "Song of Joy", "a"), ("1", "2", "Stagger Lee", "another-take")]
        )
        _no_search(monkeypatch, "search_recordings")

        result = await plugin.enrich_track(_stagger_lee())

        updates = result["updates"]
        assert (updates["disc_number"], updates["track_number"]) == (1, 2)
        assert updates["mbid"] == RECORDING_ID


def _stagger_lee(title="Stagger Lee"):
    return {
        "id": "t1",
        "title": title,
        "artist_name": "Nick Cave",
        "album_id": "al1",
        "tag_recording_id": RECORDING_ID,
    }


def _on_matched_release(slots):
    """A plugin whose album matched a release with these ``(disc, track,
    title, recording)`` slots, but whose tracklist no map was accepted for."""
    plugin = make_mb_plugin()
    plugin.db_manager.get_album_by_id = async_returning({"title": "X", "mbid": RELEASE_ID})
    media = {}
    for disc, position, title, recording in slots:
        media.setdefault(disc, []).append(
            {"position": position, "recording": {"id": recording, "title": title}}
        )
    release = {
        "id": RELEASE_ID,
        "medium-list": [
            {"position": disc, "track-list": tracks} for disc, tracks in media.items()
        ],
    }
    plugin._get_release_detail = async_returning(release)
    return plugin


@pytest_asyncio.fixture
async def db(tmp_path):
    config = LocalFilesConfig(
        music_folders=[str(tmp_path)],
        db_path=str(tmp_path / "library.db"),
        artwork_path=str(tmp_path / "art"),
    )
    await init_db(config.db_path)
    with closing(sqlite3.connect(config.db_path)) as conn:
        conn.execute("INSERT INTO artists (id, name, enriched) VALUES ('ar1', 'Nick Cave', 0)")
        conn.execute(
            "INSERT INTO albums (id, title, artist_id, enriched) "
            "VALUES ('al1', 'Murder Ballads', 'ar1', 0)"
        )
        conn.commit()
    return config


def _tracks(config, *evidence):
    with closing(sqlite3.connect(config.db_path)) as conn:
        for n, (release, artists) in enumerate(evidence):
            conn.execute(
                "INSERT INTO tracks (id, title, file_path, format, album_id, "
                "artist_id, enriched) VALUES (?, 't', ?, 'flac', 'al1', 'ar1', 0)",
                (f"t{n}", f"/m/{n}.flac"),
            )
            conn.execute(
                "INSERT INTO track_evidence (track_id, mb_release_id, mb_artist_ids, "
                "mb_recording_id) VALUES (?, ?, ?, ?)",
                (f"t{n}", release, artists, f"rec-{n}"),
            )
        conn.commit()


class TestWhatTheTagsAgreeOn:
    @pytest.mark.asyncio
    async def test_two_in_three_tracks_name_the_release(self, db):
        _tracks(db, (RELEASE_ID, None), (RELEASE_ID, None), ("other", None))
        (album,) = await AsyncEnricherDb(db).get_non_enriched_albums()
        assert album["tag_release_id"] == RELEASE_ID

    @pytest.mark.asyncio
    async def test_tracks_that_disagree_name_none(self, db):
        _tracks(db, (RELEASE_ID, None), ("other", None))
        (album,) = await AsyncEnricherDb(db).get_non_enriched_albums()
        assert album["tag_release_id"] is None

    @pytest.mark.asyncio
    async def test_only_tracks_of_one_artist_name_it(self, db):
        """A track credited to two artists says nothing of either alone."""
        both = f'["{ARTIST_ID}", "b10bbbfc-cf9e-42e0-be17-e2c3e1d2600d"]'
        _tracks(db, (None, f'["{ARTIST_ID}"]'), (None, both), (None, both))
        (artist,) = await AsyncEnricherDb(db).get_non_enriched_artists()
        assert artist["tag_artist_id"] == ARTIST_ID

    @pytest.mark.asyncio
    async def test_a_track_carries_its_own_recording(self, db):
        _tracks(db, (None, None))
        (track,) = await AsyncEnricherDb(db).get_non_enriched_tracks()
        assert track["tag_recording_id"] == "rec-0"


@pytest.mark.asyncio
async def test_cue_recording_uses_its_own_release_slot_even_if_another_part_scores_higher():
    plugin = make_mb_plugin()
    plugin.db_manager.get_album_by_id = async_returning({"title": "Equinoxe", "mbid": RELEASE_ID})
    plugin.db_manager.get_accepted_release_candidate = async_returning({
        "coverage": 1.0, "track_map": {"part4": [1, 7, "rec7"]},
    })
    def slot(number, title, length):
        return {"position": str(number), "length": str(length),
                "recording": {"id": f"rec{number}", "title": title}}
    plugin._release_cache[RELEASE_ID] = {"medium-list": [{"position": "1", "track-list": [
        slot(4, "Équinoxe, Part 4", 305000),
        slot(7, "Equinoxe, Pt. 7", 420000),
    ]}]}
    track = {"id": "part4", "album_id": "album", "artist_name": "Jean Michel Jarre",
             "title": "Equinoxe, Pt. 4", "duration": 420, "track_number": 4,
             "disc_number": 1, "cue_segment": '{"number":4}'}
    assert (await plugin.enrich_track(track))["mbid"] == "rec4"
    assert await plugin.enrich_track(dict(track, disc_number=2)) is None
