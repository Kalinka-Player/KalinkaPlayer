"""MusicBrainz identifiers are read from a file's tags, in every format."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX, UFID

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.indexer.tag_ids import TagIds, tag_ids_from_raw

RECORDING = "0e8b6a2c-6c3c-4a9e-9b2b-1f1d1c1b1a19"
RELEASE = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"
GROUP = "9c9f1380-2516-4fc9-a3e6-f9f61941d090"
RELEASE_TRACK = "2b7cfa64-9c54-3b4d-a2f3-6a1b0a5f7f6e"
ARTIST = "83d91898-7763-47d7-b03b-b92132375c47"
GUEST = "b10bbbfc-cf9e-42e0-be17-e2c3e1d2600d"


def test_id3_names_its_ids_in_txxx_frames_and_the_recording_in_a_ufid():
    ids = tag_ids_from_raw(
        {
            "UFID:http://musicbrainz.org": f"UFID(owner='http://musicbrainz.org', data=b'{RECORDING}')",
            "TXXX:MusicBrainz Album Id": RELEASE,
            "TXXX:MusicBrainz Release Group Id": GROUP,
            "TXXX:MusicBrainz Release Track Id": RELEASE_TRACK,
            "TXXX:MusicBrainz Artist Id": f"{ARTIST}\0{GUEST}",
            "TXXX:MusicBrainz Album Artist Id": ARTIST,
            "TIT2": "Stagger Lee",
        }
    )
    assert ids == TagIds(
        recording=RECORDING,
        release=RELEASE,
        release_group=GROUP,
        release_track=RELEASE_TRACK,
        artists=(ARTIST, GUEST),
        album_artists=(ARTIST,),
    )


def test_real_id3_frames_read_as_the_index_keeps_them():
    """str() of each frame, as the evidence stores ID3 tags."""
    tags = ID3()
    tags.add(UFID(owner="http://musicbrainz.org", data=RECORDING.encode()))
    tags.add(TXXX(desc="MusicBrainz Album Id", text=[RELEASE]))
    tags.add(TXXX(desc="MusicBrainz Artist Id", text=[ARTIST, GUEST]))

    ids = tag_ids_from_raw({key: str(frame) for key, frame in tags.items()})

    assert (ids.recording, ids.release, ids.artists) == (
        RECORDING, RELEASE, (ARTIST, GUEST),
    )


def test_vorbis_comments_name_the_recording_its_track_id():
    ids = tag_ids_from_raw(
        {
            "musicbrainz_trackid": [RECORDING],
            "musicbrainz_releasetrackid": [RELEASE_TRACK],
            "musicbrainz_albumid": [RELEASE],
            "musicbrainz_artistid": [ARTIST, GUEST],
        }
    )
    assert (ids.recording, ids.release_track, ids.release, ids.artists) == (
        RECORDING, RELEASE_TRACK, RELEASE, (ARTIST, GUEST),
    )


def test_mp4_freeform_atoms_are_read_by_their_lower_case_names():
    ids = tag_ids_from_raw(
        {"musicbrainz track id": [RECORDING], "musicbrainz album id": [RELEASE]}
    )
    assert (ids.recording, ids.release) == (RECORDING, RELEASE)


def test_ids_are_kept_in_lower_case():
    assert tag_ids_from_raw({"MUSICBRAINZ_ALBUMID": [RELEASE.upper()]}).release == RELEASE


def test_a_value_that_is_not_an_id_is_none():
    assert tag_ids_from_raw({"musicbrainz_albumid": ["unknown"]}) == TagIds()


def test_two_different_values_for_one_id_are_none():
    """A file that cannot agree with itself identifies nothing."""
    ids = tag_ids_from_raw({"musicbrainz_albumid": [RELEASE, GROUP]})
    assert ids.release is None


def test_an_artist_listed_twice_is_kept_once_in_its_place():
    ids = tag_ids_from_raw({"musicbrainz_artistid": [ARTIST, GUEST, ARTIST]})
    assert ids.artists == (ARTIST, GUEST)


def test_no_tags_name_nothing():
    assert tag_ids_from_raw(None) == TagIds()


@pytest_asyncio.fixture
async def library(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "library.db"),
        artwork_path=str(tmp_path / "art"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    return FileIndexer(config, AsyncIndexerDb(config)), music, config


def _flac(path, **tags):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    audio = FLAC(str(path))
    for key, value in tags.items():
        audio[key] = value
    audio.save()
    return str(path)


def _ids(config, track_id):
    with closing(sqlite3.connect(config.db_path)) as conn:
        return conn.execute(
            "SELECT mb_recording_id, mb_release_id, mb_artist_ids "
            "FROM track_evidence WHERE track_id = ?",
            (track_id,),
        ).fetchone()


@pytest.mark.asyncio
async def test_indexing_keeps_the_ids_beside_the_tags(library):
    fi, music, config = library
    path = _flac(
        music / "a.flac", title="T", artist="A", album="X",
        musicbrainz_trackid=RECORDING, musicbrainz_albumid=RELEASE,
        musicbrainz_artistid=ARTIST,
    )
    track_id = (await fi.process_file(path))["tracks"]

    assert _ids(config, track_id) == (RECORDING, RELEASE, json.dumps([ARTIST]))


@pytest.mark.asyncio
async def test_ids_removed_from_the_tags_are_removed(library):
    fi, music, config = library
    path = _flac(music / "a.flac", title="T", musicbrainz_albumid=RELEASE)
    track_id = (await fi.process_file(path))["tracks"]
    audio = FLAC(path)
    del audio["musicbrainz_albumid"]
    audio.save()

    await fi.process_file(path, force=True)

    assert _ids(config, track_id) == (None, None, None)


@pytest.mark.asyncio
async def test_a_library_read_before_ids_were_kept_gets_them_without_a_read(
    library, monkeypatch
):
    fi, music, config = library
    path = _flac(music / "a.flac", title="T", musicbrainz_albumid=RELEASE)
    track_id = (await fi.process_file(path))["tracks"]
    with closing(sqlite3.connect(config.db_path)) as conn:
        conn.execute("UPDATE track_evidence SET mb_release_id = NULL")
        conn.execute("DELETE FROM indexer_state WHERE key = 'tag_ids'")
        conn.commit()

    def no_read(storage, path):
        raise AssertionError(f"{path} was opened")

    monkeypatch.setattr(fi, "_extract_metadata", no_read)
    await fi._backfill_tag_ids()
    assert _ids(config, track_id)[1] == RELEASE

    with closing(sqlite3.connect(config.db_path)) as conn:
        conn.execute("UPDATE track_evidence SET mb_release_id = NULL")
        conn.commit()
    await fi._backfill_tag_ids()
    assert _ids(config, track_id)[1] is None
