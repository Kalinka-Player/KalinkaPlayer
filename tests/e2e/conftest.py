"""Fixtures for the end-to-end tests.

One server from this checkout for the whole run, started through
scripts/dev_run.sh in a throwaway prefix on a free port on lo, with an album
of short FLAC files the tests write as its library. Nothing optional is on, so
a venv fresh from ``make dev-setup`` is all it needs, and nothing it depends
on is past the machine: the library's online lookups, the plugin catalog,
Jamendo and the release check are off.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import pytest

from music import SOURCE, TITLES, LibraryTrack, plant_album, track_path
from queue_events import QueueEvents
from renderer import FakeRenderer
from server_instance import KalinkaInstance, free_port
from waiting import scan_finished, wait_until

logging.getLogger("httpx").setLevel(logging.WARNING)

REPO_ROOT = Path(__file__).resolve().parents[2]

INDEX_TIMEOUT_S = 120.0


@pytest.fixture(scope="session")
def kalinka(tmp_path_factory, report_server_log, request) -> KalinkaInstance:
    prefix = tmp_path_factory.mktemp("kalinka")
    # Outside the throwaway prefix, so the next run finds a killed run's server.
    instance = KalinkaInstance(
        REPO_ROOT, prefix, free_port(), Path(sys.prefix), REPO_ROOT / "tmp" / "e2e"
    )
    report_server_log(instance)
    library = {"input_modules.localfiles.music_folders": [str(instance.music_dir)]}
    if os.getenv("KALINKA_SEEK_SMB"):
        from tests.system.samba import SambaShare

        port = free_port()
        share = SambaShare(instance.music_dir, port, name=f"kalinka-seek-{port}")
        share.start()
        request.addfinalizer(share.stop)
        library = {
            "input_modules.localfiles.music_folders": [],
            "input_modules.localfiles.music_sources": [
                {
                    "id": "samba",
                    "kind": "smb",
                    "location": {"host": "127.0.0.1", "port": port, "path": "public"},
                    "authentication": {"mode": "guest"},
                }
            ],
        }
    instance.configure(
        {
            "base_config.server.plugin_catalog_enabled": False,
            "base_config.server.update_check": False,
            "base_config.queue.keep_playing": False,
            **library,
            "input_modules.localfiles.ai_search.enabled": False,
            "input_modules.localfiles.enricher.enabled": False,
            "input_modules.jamendo.enabled": False,
        }
    )
    plant_album(instance.music_dir)
    try:
        instance.start()
        yield instance
    finally:
        instance.stop()
    _check_nothing_went_wrong(instance)


def _check_nothing_went_wrong(instance: KalinkaInstance) -> None:
    """Nothing the tests do is a fault, so a log a user could send for
    support says none happened: no error, and no traceback at any level."""
    assert any(level == "INFO" for level, _ in instance.log_records()), (
        "the server log does not read as the server's log format"
    )
    wrong = instance.faults()
    assert not wrong, "the server logged:\n" + "\n".join(wrong)


@pytest.fixture(scope="session")
def album(kalinka: KalinkaInstance) -> list[LibraryTrack]:
    """The planted album's tracks in order, once the library lists them all."""
    listed: dict[str, str] = {}

    def all_listed() -> bool:
        if not scan_finished(kalinka.indexer_status().get("indexing")):
            return False
        items = kalinka.get(f"/browse/kalinka:{SOURCE}:catalog:tracks", limit=50)
        listed.update(
            (item["track"]["title"], item["track"]["id"]) for item in items["items"]
        )
        return set(TITLES) <= set(listed)

    wait_until(
        all_listed,
        timeout=INDEX_TIMEOUT_S,
        what="the library to list every planted track",
        progress=lambda: f"listed {sorted(listed)}",
    )
    return [
        LibraryTrack(title, listed[title], track_path(kalinka.music_dir, number, title))
        for number, title in enumerate(TITLES, start=1)
    ]


@pytest.fixture(autouse=True)
def idle_queue(kalinka: KalinkaInstance) -> None:
    """Every test starts with nothing playing and nothing queued."""
    kalinka.put("/queue/stop")
    kalinka.put("/queue/clear")


@pytest.fixture
def renderer(kalinka: KalinkaInstance):
    with FakeRenderer(kalinka.base_url) as renderer:
        yield renderer
        # Else the next test's renderer is handed this one's track to resume.
        kalinka.put("/queue/stop")


@pytest.fixture
def events(kalinka: KalinkaInstance):
    with QueueEvents(kalinka.base_url) as events:
        yield events


@pytest.fixture
def play(kalinka: KalinkaInstance, album, renderer, events):
    """Queues the album and plays it from track ``index``, as the app's Play
    does, and returns the playback state once the renderer says it plays."""

    def play(index: int = 0) -> dict:
        kalinka.post("/queue/add", json=[track.entity_id for track in album])
        events.send("play", index=index)
        return events.await_playback("PLAYING", index=index)

    return play
