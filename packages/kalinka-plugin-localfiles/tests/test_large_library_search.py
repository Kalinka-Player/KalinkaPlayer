"""Exercise both search requests the app makes for a typed or suggested query.

Set KALINKA_SYSTEM_TEST_LARGE_TRACKS=47000 for a device-sized run. Only
the encoder is stubbed, so this needs neither model downloads nor music.
"""

import asyncio
import os
import queue
import sqlite3

import httpx
import numpy as np
import pytest
import sqlite_vec
from fastapi import FastAPI

from kalinka_server.config_model import SearchConfig
from kalinka_server.module_timeout import TimeLimitedInputModule
from kalinka_server.search_route import register_search_routes
from kalinka_server.suggestions import build_candidates

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule
from kalinka_plugin_localfiles.searcher import searcher
from kalinka_plugin_localfiles.searcher.searcher_db import AsyncSearcherDb


def _seed(path, count):
    with sqlite3.connect(path) as conn:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.execute("CREATE TEMP TABLE numbers (n INTEGER PRIMARY KEY)")
        conn.executemany("INSERT INTO numbers VALUES (?)", ((i,) for i in range(count)))
        conn.executescript("""
            INSERT INTO artists (id, name)
            SELECT 'ar'||n, 'Artist Número '||n FROM numbers WHERE n % 50 = 0;
            INSERT INTO albums (id, title, artist_id, year)
            SELECT 'al'||n, 'Album '||n, 'ar'||(n-n%50),
                   CASE WHEN n%100=0 THEN 1985 ELSE 2005 END
            FROM numbers WHERE n % 10 = 0;
            INSERT INTO tracks (id, title, album_id, artist_id, file_path, format, duration,
                                embedding_clap_audio, mood_valence, mood_arousal)
            SELECT 't'||n, CASE WHEN n%5=0 THEN 'Rêverie ' ELSE 'Song ' END||n,
                   'al'||(n-n%10), 'ar'||(n-n%50), '/'||n||'.flac', 'flac', 180,
                   zeroblob(512), n%10, n%7 FROM numbers;
            INSERT INTO vec_tracks_clap(track_id, embedding)
            SELECT id, vec_int8(embedding_clap_audio) FROM tracks;
        """)


@pytest.mark.asyncio
async def test_large_library_answers_typed_and_home_searches(tmp_path, monkeypatch):
    config = LocalFilesConfig(
        db_path=str(tmp_path / "library.db"),
        artwork_path=str(tmp_path / "art"),
        ai_search={"enabled": True},
    )
    await init_db(config.db_path)
    _seed(
        config.db_path, int(os.environ.get("KALINKA_SYSTEM_TEST_LARGE_TRACKS", "10000"))
    )
    requests, replies = queue.Queue(), queue.Queue()
    library = LocalFilesInputModule(
        config, LocalFilesInputModuleDb(config), requests, replies
    )
    source = TimeLimitedInputModule(library, "localfiles")
    app = FastAPI()
    register_search_routes(app, lambda _: [source], lambda _: [source], SearchConfig)

    async def encode(query):
        return bytes(512)

    worker = searcher.SearchWorker(config, AsyncSearcherDb(config))
    await worker.db._check_vec_available()
    monkeypatch.setattr(worker, "_encode_query_blob", encode)
    monkeypatch.setattr(searcher, "np", np)
    worker._mood_index = (["calm"], np.array([[5.0, 2.0]]), np.zeros((1, 512)))
    task = asyncio.create_task(
        worker._run_search_handler(requests, replies, asyncio.Event())
    )
    try:
        suggestion = next(
            c.query
            for c in build_candidates()
            if c.query.endswith("for studying") and c.query.startswith("calm ")
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            decade = "80s electronic music"
            for query, expected_names in [
                ("reverie numero", True),
                (decade, False),
                (suggestion, False),
            ]:
                params = {"query": query, "sources": "localfiles"}
                names, smart = await asyncio.gather(
                    client.get("/search/matches", params=params),
                    client.get("/ai_search", params=params),
                )
                print(
                    f"{query!r} | names {names.elapsed.total_seconds():.3f}s"
                    f" | Smart Search {smart.elapsed.total_seconds():.3f}s"
                )
                assert names.status_code == smart.status_code == 200
                assert bool(names.json()["items"]) == expected_names
                tracks = smart.json()["items"][0]["sections"]
                assert tracks
                if query == decade:
                    assert all(int(t["name"].split()[-1]) % 100 < 10 for t in tracks)

            # Without the index the same suggestion is unavailable, never
            # a successful empty listing like the literal match above.
            worker.db._vec_available = False
            failed = await client.get("/ai_search", params=params)
            assert failed.status_code == 503
            assert failed.json()["detail"]["source"] == "localfiles"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
