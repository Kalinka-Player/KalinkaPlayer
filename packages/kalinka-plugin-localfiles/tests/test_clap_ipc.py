"""Tests for CLAP text-encoding IPC between searcher and embedder."""

import asyncio
import multiprocessing
import threading
from unittest.mock import Mock, patch

import pytest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.ipc import RequestChannel, reply
from kalinka_plugin_localfiles.searcher.searcher import SearchWorker
from kalinka_plugin_localfiles.searcher.searcher_db import AsyncSearcherDb


async def _async_noop(*args, **kwargs):
    return None


def _make_config(**overrides) -> LocalFilesConfig:
    return LocalFilesConfig(**overrides)


def _make_worker(
    text_encode_req=None, text_encode_resp=None
) -> SearchWorker:
    config = _make_config()
    db = Mock(spec=AsyncSearcherDb)
    db._vec_available = True
    return SearchWorker(config, db, text_encode_req, text_encode_resp)


class TestSearchWorkerEncodeQueryText:
    """SearchWorker._encode_query_text sends IPC and returns the blob."""

    def test_returns_blob_from_embedder(self):
        req_q = multiprocessing.Queue()
        resp_q = multiprocessing.Queue()
        worker = _make_worker(req_q, resp_q)

        fake_blob = b"\x00" * 2048  # 512 floats * 4 bytes
        # Simulate embedder responding
        def fake_embedder():
            msg = req_q.get(timeout=5)
            assert msg["query"] == "relaxing piano"
            reply(resp_q, msg, {"blob": fake_blob})

        t = threading.Thread(target=fake_embedder)
        t.start()

        result = worker._encode_query_text("relaxing piano")
        t.join(timeout=5)

        assert result == fake_blob

    def test_failed_encoder_is_unavailable(self):
        req_q = multiprocessing.Queue()
        resp_q = multiprocessing.Queue()
        worker = _make_worker(req_q, resp_q)

        def fake_embedder():
            reply(resp_q, req_q.get(timeout=5), {"blob": None})

        t = threading.Thread(target=fake_embedder)
        t.start()

        with pytest.raises(RuntimeError, match="encoder unavailable"):
            worker._encode_query_text("some query")
        t.join(timeout=5)

    def test_returns_none_when_no_queues(self):
        worker = _make_worker(None, None)
        result = worker._encode_query_text("some query")
        assert result is None

    def test_missing_encoder_reply_times_out(self):
        req_q = multiprocessing.Queue()
        resp_q = multiprocessing.Queue()
        worker = _make_worker(req_q, resp_q)
        worker._embedder = RequestChannel(req_q, resp_q, timeout=0.1)

        with pytest.raises(TimeoutError):
            worker._encode_query_text("timeout query")


async def _ask_handler(handler, request: dict) -> dict:
    """Run a request handler loop, ask it one thing, and stop it."""
    req_q, resp_q = multiprocessing.Queue(), multiprocessing.Queue()
    shutdown = asyncio.Event()
    task = asyncio.create_task(handler(req_q, resp_q, shutdown))
    try:
        return await asyncio.get_running_loop().run_in_executor(
            None, RequestChannel(req_q, resp_q, timeout=10).ask, request
        )
    finally:
        shutdown.set()
        await task


class TestHandlersAnswerTheirOwnRequest:
    """Both answering loops echo the request id; without it every ask would
    time out once the asker matches replies to requests."""

    @pytest.mark.asyncio
    async def test_embedder_text_encode_handler(self):
        from kalinka_plugin_localfiles.embedder.embedder import EmbeddingWorker
        from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb

        worker = EmbeddingWorker(_make_config(), Mock(spec=AsyncEmbedderDb))
        worker._ensure_text_model = lambda: True
        worker._encode_query = lambda query: f"vector:{query}".encode()

        answer = await _ask_handler(
            worker._run_text_encode_handler, {"query": "piano"}
        )

        assert answer["blob"] == b"vector:piano"

    @pytest.mark.asyncio
    async def test_searcher_search_handler(self):
        worker = _make_worker()

        async def fake_search(query, limit):
            return {"tracks": [f"{query}:{limit}"]}

        worker._do_search = fake_search

        answer = await _ask_handler(
            worker._run_search_handler, {"query": "piano", "limit": 3}
        )

        assert answer["tracks"] == ["piano:3"]


class _TracksDb:
    def __init__(self, *tracks):
        self._tracks = {t["id"]: t for t in tracks}

    def get_tracks_by_ids(self, track_ids):
        return [self._tracks[i] for i in track_ids if i in self._tracks]

    def get_album_by_id(self, album_id):
        return None


def _track(tmp_path, track_id: str, title: str) -> dict:
    return {
        "id": track_id,
        "album_id": "album_1",
        "artist_id": "artist_1",
        "album_title": "Album",
        "artist_name": "Artist",
        "title": title,
        "duration": 100,
        "format": "audio/mpeg",
        "file_path": str(tmp_path / "music" / f"{track_id}.mp3"),
    }


def _make_module(tmp_path, db, req_q, resp_q):
    from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule

    config = _make_config(
        music_folders=[str(tmp_path / "music")],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
    )
    return LocalFilesInputModule(config, db, req_q, resp_q)


class TestAiSearchAfterATimeout:
    @pytest.mark.asyncio
    async def test_the_next_search_gets_its_own_tracks(self, tmp_path):
        """A search that timed out leaves the searcher's late answer queued;
        the next search must not show it."""
        req_q, resp_q = multiprocessing.Queue(), multiprocessing.Queue()
        module = _make_module(
            tmp_path,
            _TracksDb(
                _track(tmp_path, "track_first", "First"),
                _track(tmp_path, "track_second", "Second"),
            ),
            req_q,
            resp_q,
        )

        module._searcher = RequestChannel(req_q, resp_q, timeout=0.2)
        with pytest.raises(TimeoutError):
            await module.ai_search("first")
        reply(resp_q, req_q.get(timeout=5), {"tracks": ["track_first"]})

        def searcher():
            reply(resp_q, req_q.get(timeout=5), {"tracks": ["track_second"]})

        thread = threading.Thread(target=searcher)
        thread.start()
        module._searcher = RequestChannel(req_q, resp_q, timeout=5)
        result = await module.ai_search("second")
        thread.join()

        [card] = result.items
        assert [item.name for item in card.sections] == ["Second"]

    @pytest.mark.asyncio
    async def test_a_closed_searcher_channel_fails_the_request(self, tmp_path):
        module = _make_module(
            tmp_path, _TracksDb(), multiprocessing.Queue(), multiprocessing.Queue()
        )
        module._searcher = Mock(
            ask=Mock(side_effect=ValueError("Queue is closed")), timeout=5
        )

        with pytest.raises(ValueError, match="closed"):
            await module.ai_search("piano")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [TimeoutError, RuntimeError])
    async def test_search_worker_failure_survives_ipc(self, tmp_path, failure):
        worker = _make_worker()

        async def fail(query, limit):
            raise failure("search failed")

        worker._do_search = fail
        answer = await _ask_handler(worker._run_search_handler, {"query": "piano"})
        module = _make_module(tmp_path, _TracksDb(), None, None)
        module._searcher = Mock(ask=Mock(return_value=answer), timeout=5)
        with pytest.raises(failure):
            await module.ai_search("piano")

    @pytest.mark.asyncio
    async def test_a_search_cancelled_while_waiting_is_never_sent(self, tmp_path):
        module = _make_module(
            tmp_path, _TracksDb(), multiprocessing.Queue(), multiprocessing.Queue()
        )
        asked = threading.Event()
        answer = threading.Event()

        def ask(request):
            asked.set()
            answer.wait(timeout=5)
            return {"tracks": []}

        module._searcher = Mock(ask=Mock(side_effect=ask), timeout=5)
        first = asyncio.create_task(module.ai_search("first"))
        await asyncio.get_running_loop().run_in_executor(None, asked.wait, 5)
        waiting = asyncio.create_task(module.ai_search("second"))
        await asyncio.sleep(0.1)
        waiting.cancel()
        answer.set()
        await first
        with pytest.raises(asyncio.CancelledError):
            await waiting

        module._searcher.ask.assert_called_once()

    @pytest.mark.asyncio
    async def test_every_search_gives_up_in_time_while_the_searcher_is_stuck(
        self, tmp_path
    ):
        module = _make_module(
            tmp_path, _TracksDb(), multiprocessing.Queue(), multiprocessing.Queue()
        )
        unstuck = threading.Event()

        def ask(request):
            unstuck.wait(timeout=10)
            return {"tracks": []}

        module._searcher = Mock(ask=Mock(side_effect=ask), timeout=0.2)
        searches = [module.ai_search(query) for query in ("first", "second", "third")]
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*searches, return_exceptions=True), timeout=5
            )
        finally:
            unstuck.set()

        assert all(isinstance(result, TimeoutError) for result in results)


class TestSearchWorkerKnnLegAvailability:
    """_knn_leg returns [] when IPC queues are not available."""

    @pytest.mark.asyncio
    async def test_knn_leg_returns_empty_without_queues(self):
        worker = _make_worker(None, None)
        result = await worker._knn_leg("test query", 50)
        assert result == []

    @pytest.mark.asyncio
    async def test_knn_leg_needs_the_audio_index_for_an_encoded_query(self):
        worker = _make_worker()
        worker.db.knn_search_audio.side_effect = RuntimeError("index unavailable")
        with pytest.raises(RuntimeError, match="index unavailable"):
            await worker._knn_leg("test query", 50, bytes(512))
        worker.db.knn_search_audio.assert_awaited_once_with(bytes(512), 50, required=True)


class TestAiSearchIsOneSwitch:
    """The index and the query path cannot be enabled apart."""

    def test_disabled_by_default(self):
        assert _make_config().ai_search.enabled is False

    def test_single_flag_gates_both_halves(self):
        """Both subprocesses read one flag, so neither can run alone —
        vectors nothing reads and a query path with nothing to read were
        both reachable when this was two settings."""
        config = _make_config(ai_search={"enabled": True})
        assert config.ai_search.enabled is True
        assert not hasattr(config, "searcher")
        assert not hasattr(config, "embedder")


def _set_up(ai_search_enabled: bool, tmp_path):
    """Run setup() with the subprocess/DB machinery stubbed out. Returns the
    (request, response) queues handed to the input module, and the stand-in
    for multiprocessing.Process."""
    from kalinka_plugin_localfiles import module_setup

    config = _make_config(
        ai_search={"enabled": ai_search_enabled},
        db_path=str(tmp_path / "lf.db"),
        artwork_path=str(tmp_path / "art"),
        music_folders=[str(tmp_path)],
    )
    captured = {}

    def fake_module(
        cfg,
        db,
        req=None,
        resp=None,
        storage_source=None,
        scan_control=None,
        librarian_alive=None,
        background_folders=False,
    ):
        assert scan_control is not None
        assert callable(librarian_alive)
        assert background_folders
        captured["queues"] = (req, resp)
        return Mock()

    process = Mock()
    with patch.object(module_setup, "LocalFilesInputModule", fake_module), \
            patch.object(module_setup, "init_db", _async_noop), \
            patch.object(module_setup.multiprocessing, "Process", process), \
            patch.object(module_setup, "SmbHostDiscovery", Mock), \
            patch.object(
                module_setup.KalinkaPluginLocalFiles,
                "_evaluate_subfeatures",
                _async_noop,
            ):
        plugin = module_setup.KalinkaPluginLocalFiles()
        asyncio.run(plugin.setup(Mock(config=config)))
        plugin._log_listener.stop()
    return captured["queues"], process


class TestSearchQueueWiring:
    """The input module gets search queues only when a searcher reads them."""


    def test_no_queues_when_ai_search_disabled(self, tmp_path):
        """A request nobody reads would block ai_search() for the full
        IPC timeout, stalling the whole assembled search response."""
        assert _set_up(False, tmp_path)[0] == (None, None)

    def test_queues_wired_when_ai_search_enabled(self, tmp_path):
        assert all(q is not None for q in _set_up(True, tmp_path)[0])


def test_the_embedder_reads_the_busy_flag_the_librarian_sets(tmp_path):
    _, process = _set_up(True, tmp_path)
    args = {
        call.kwargs["target"].__module__: call.kwargs["args"]
        for call in process.call_args_list
    }
    scan_control = args["kalinka_plugin_localfiles.librarian"][-1]
    assert args["kalinka_plugin_localfiles.embedder.embedder"][-1] is scan_control.busy
