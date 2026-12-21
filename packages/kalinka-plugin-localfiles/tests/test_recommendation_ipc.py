"""The library's recommendations as the server and the app reach them: queue
continuation, albums you may like, and searches that name a decade or an
origin."""

import asyncio
import os
import sqlite3
import tempfile
from unittest.mock import Mock

import numpy as np
import pytest

from kalinka_plugin_sdk.datamodel import EntityId, EntityType
from kalinka_plugin_sdk.inputmodule import ContinuationRequest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_connection import LibraryConnection
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb
from kalinka_plugin_localfiles.embedding_utils import encode_embedding, normalise
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.searcher import searcher as searcher_mod
from kalinka_plugin_localfiles.searcher.searcher import SearchWorker
from kalinka_plugin_localfiles.searcher.searcher_db import AsyncSearcherDb


def _direction(seed):
    return normalise(np.random.default_rng(seed).standard_normal(512).astype(np.float32))


def _seed(path):
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO artists (id, name, last_updated) VALUES ('ar', 'Artist', 1)")
        for album, year, direction in (("al-70s", 1974, 1), ("al-90s", 1996, 2)):
            conn.execute(
                "INSERT INTO albums (id, title, artist_id, year, last_updated) VALUES (?, ?, 'ar', ?, 1)",
                (album, album, year),
            )
            for n in range(2):
                vector = normalise(_direction(direction) + 0.2 * _direction(10 * direction + n))
                conn.execute(
                    "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format,"
                    " last_updated, embedding_clap_audio) VALUES (?, ?, ?, 'ar', ?, 'flac', 1, ?)",
                    (f"{album}-{n}", f"{album} {n}", album, f"/m/{album}-{n}", encode_embedding(vector)),
                )


@pytest.fixture
def config():
    d = tempfile.mkdtemp()
    cfg = LocalFilesConfig(db_path=os.path.join(d, "l.db"), artwork_path=os.path.join(d, "art"))
    asyncio.run(init_db(cfg.db_path))
    _seed(cfg.db_path)
    return cfg


def _module(config, answer):
    from kalinka_plugin_localfiles.library_reads import LibraryReads
    from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule

    module = LocalFilesInputModule.__new__(LocalFilesInputModule)
    module.db_manager = LocalFilesInputModuleDb(config)
    module._reads = LibraryReads()
    module._music_folders = []
    module._search_lock = asyncio.Lock()
    module._searcher = None if answer is None else Mock(ask=Mock(return_value=answer), timeout=5)
    return module


@pytest.mark.asyncio
async def test_continuation_asks_the_searcher_with_the_whole_request(config):
    module = _module(config, {"tracks": ["al-70s-1", "al-70s-0"]})
    request = ContinuationRequest(seeds=["a", "b"], avoid=["c"], exclude=["a", "b", "c"], count=2)

    assert await module.continue_queue(request) == ["al-70s-1", "al-70s-0"]
    module._searcher.ask.assert_called_once_with(
        {"op": "continue", "seeds": ["a", "b"], "avoid": ["c"], "exclude": ["a", "b", "c"], "count": 2}
    )


@pytest.mark.asyncio
async def test_continuation_without_a_searcher_or_answer_proposes_nothing(config):
    assert await _module(config, None).continue_queue(ContinuationRequest(seeds=["a"])) == []
    failing = _module(config, {})
    failing._searcher.ask.side_effect = ValueError("Queue is closed")
    assert await failing.continue_queue(ContinuationRequest(seeds=["a"])) == []


@pytest.mark.asyncio
async def test_albums_you_may_like_list_in_the_searchers_order(config):
    module = _module(config, {"albums": ["al-90s", "al-70s"]})

    result = await module.browse(EntityId(id="for-you", type=EntityType.CATALOG, source="localfiles"))

    assert [item.id.id for item in result.items] == ["al-90s", "al-70s"]
    assert module._searcher.ask.call_args.args[0]["op"] == "albums"


def test_the_root_offers_album_recommendations_only_with_a_searcher(config):
    with_searcher = [item.id.id for item in _module(config, {})._browse_root(0, 20).items]
    without = [item.id.id for item in _module(config, None)._browse_root(0, 20).items]

    assert "for-you" in with_searcher
    assert "for-you" not in without


def _worker(config):
    searcher_mod._ensure_numpy()
    worker = SearchWorker(config, AsyncSearcherDb(config))
    worker._mood_index = [["calm"], np.array([[5.0, 2.0]], np.float32), np.eye(1, 512, dtype=np.float32)]
    return worker


@pytest.mark.asyncio
async def test_the_searcher_serves_each_kind_of_request(config):
    worker = _worker(config)
    worker._recommender = Mock()

    async def next_tracks(*args):
        return ["t"]

    async def albums_for_you(count):
        return ["a"] * count

    worker._recommender.next_tracks = Mock(side_effect=next_tracks)
    worker._recommender.albums_for_you = Mock(side_effect=albums_for_you)

    assert await worker._handle({"op": "continue", "seeds": ["s"], "count": 1}) == {"tracks": ["t"]}
    assert await worker._handle({"op": "albums", "count": 2}) == {"albums": ["a", "a"]}
    worker._recommender.next_tracks.assert_called_once_with(["s"], [], [], 1)


@pytest.mark.asyncio
async def test_a_search_naming_a_decade_keeps_to_albums_of_that_decade(config, monkeypatch):
    worker = _worker(config)

    async def nineties_like(_query):
        return encode_embedding(_direction(2))

    monkeypatch.setattr(worker, "_encode_query_blob", nineties_like)

    seventies = await worker._do_search("70s rock", 10)
    fifties = await worker._do_search("50s rock", 10)

    assert set(seventies["tracks"]) == {"al-70s-0", "al-70s-1"}
    assert fifties == {"tracks": []}


@pytest.mark.asyncio
async def test_a_library_that_knows_no_years_does_not_filter_by_decade(config, monkeypatch):
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE albums SET year = NULL, original_year = NULL")
    worker = _worker(config)

    async def nineties_like(_query):
        return encode_embedding(_direction(2))

    asked_within = []

    async def knn_leg(_query, _limit, _blob=None, within=None):
        asked_within.append(within)
        return [{"track_id": "al-90s-0", "distance": 0.1}]

    monkeypatch.setattr(worker, "_encode_query_blob", nineties_like)
    monkeypatch.setattr(worker, "_knn_leg", knn_leg)

    found = await worker._do_search("70s rock", 10)

    assert asked_within == [None]
    assert "al-90s-0" in found["tracks"]


@pytest.mark.asyncio
async def test_a_search_naming_an_origin_keeps_to_tracks_sung_there_or_by_its_artists(config, monkeypatch):
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE albums SET language = 'ita' WHERE id = 'al-70s'")
        conn.execute("UPDATE albums SET language = 'English' WHERE id = 'al-90s'")
    worker = _worker(config)

    async def nineties_like(_query):
        return encode_embedding(_direction(2))

    monkeypatch.setattr(worker, "_encode_query_blob", nineties_like)

    assert set((await worker._do_search("italian rock", 10))["tracks"]) == {"al-70s-0", "al-70s-1"}
    assert await worker._do_search("japanese rock", 10) == {"tracks": []}

    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE artists SET country = 'it' WHERE id = 'ar'")

    assert len((await worker._do_search("italian rock", 10))["tracks"]) == 4
    assert set((await worker._do_search("italian 90s", 10))["tracks"]) == {"al-90s-0", "al-90s-1"}


@pytest.mark.asyncio
async def test_a_library_that_knows_no_language_or_country_does_not_filter_by_origin(config, monkeypatch):
    worker = _worker(config)

    async def nineties_like(_query):
        return encode_embedding(_direction(2))

    asked_within = []

    async def knn_leg(_query, _limit, _blob=None, within=None):
        asked_within.append(within)
        return [{"track_id": "al-90s-0", "distance": 0.1}]

    monkeypatch.setattr(worker, "_encode_query_blob", nineties_like)
    monkeypatch.setattr(worker, "_knn_leg", knn_leg)

    await worker._do_search("italian rock", 10)
    await worker._do_search("italian 70s rock", 10)

    assert asked_within == [None, {"al-70s-0", "al-70s-1"}]


async def _indexed_worker(config):
    """A worker over the fixture library with its vectors in the KNN index."""
    pytest.importorskip("sqlite_vec")
    with sqlite3.connect(config.db_path) as conn:
        vectors = dict(conn.execute("SELECT id, embedding_clap_audio FROM tracks"))
    embedder_db = AsyncEmbedderDb(config)
    await embedder_db._check_vec_available()
    await embedder_db.schedule_new_jobs(4)
    for job in await embedder_db.claim_batch("clap_audio", len(vectors)):
        track_id = job["entity_id"]
        await embedder_db.complete_clap_job(job["id"], track_id, vectors[track_id], version=4)
    config.ai_search.knn_candidate_limit = 2
    worker = _worker(config)
    await worker.db._check_vec_available()
    return worker


@pytest.mark.asyncio
async def test_a_large_selection_reads_the_vector_index_once(config, monkeypatch):
    worker = await _indexed_worker(config)
    execute = LibraryConnection.execute
    reads = []

    def record(conn, sql, *args):
        if "vec_tracks_clap" in sql:
            reads.append(sql)
        return execute(conn, sql, *args)

    monkeypatch.setattr(LibraryConnection, "execute", record)
    # A decade can include thousands of tracks that have yet to be embedded.
    ids = ["al-70s-0", *(f"pending-{i}" for i in range(2000)), "al-70s-1"]
    vectors = await worker.db.get_track_vectors(ids)
    assert set(vectors) == {"al-70s-0", "al-70s-1"}
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_a_facet_matching_more_than_the_index_answers_takes_the_indexs_nearest(config, monkeypatch):
    worker = await _indexed_worker(config)
    monkeypatch.setattr(searcher_mod, "KNN_MAX", 3)
    asked = []
    knn = worker.db.knn_search_audio

    async def counting_knn(blob, limit):
        asked.append(limit)
        return await knn(blob, limit)

    async def nineties_like(_query):
        return encode_embedding(_direction(2))

    monkeypatch.setattr(worker.db, "knn_search_audio", counting_knn)
    monkeypatch.setattr(worker, "_encode_query_blob", nineties_like)

    found = (await worker._do_search("70s and 90s rock", 10))["tracks"]

    assert asked == [3]
    assert set(found) == {"al-90s-0", "al-90s-1"}


@pytest.mark.asyncio
async def test_a_facet_too_few_of_the_indexs_nearest_match_is_ranked_exactly(config, monkeypatch):
    worker = await _indexed_worker(config)
    monkeypatch.setattr(searcher_mod, "KNN_MAX", 1)

    async def nineties_like(_query):
        return encode_embedding(_direction(2))

    monkeypatch.setattr(worker, "_encode_query_blob", nineties_like)

    assert set((await worker._do_search("70s rock", 10))["tracks"]) == {"al-70s-0", "al-70s-1"}


@pytest.mark.asyncio
async def test_a_search_whose_facets_cannot_be_read_is_not_filtered(config, monkeypatch):
    worker = _worker(config)

    async def nineties_like(_query):
        return encode_embedding(_direction(2))

    async def unreadable(_facets):
        return None

    asked_within = []

    async def knn_leg(_query, _limit, _blob=None, within=None):
        asked_within.append(within)
        return [{"track_id": "al-90s-0", "distance": 0.1}]

    monkeypatch.setattr(worker, "_encode_query_blob", nineties_like)
    monkeypatch.setattr(worker.db, "tracks_matching", unreadable)
    monkeypatch.setattr(worker, "_knn_leg", knn_leg)

    assert (await worker._do_search("70s rock", 10))["tracks"] == ["al-90s-0"]
    assert asked_within == [None]
