"""The queue outlives the server: the in-app restart, which scripts/dev_run.sh
carries out by relaunching the server, brings it back as it was."""

from __future__ import annotations

from queue_events import QueueEvents


def test_the_queue_and_its_place_come_back_after_a_restart(kalinka, album, play):
    play(1)

    kalinka.restart()

    queued = [track.entity_id for track in album]
    listed = kalinka.get("/queue/list", limit=50)["items"]
    assert [track["id"] for track in listed] == queued
    with QueueEvents(kalinka.base_url) as events:
        assert [track["id"] for track in events.replay["track_list"]] == queued
        playback = events.replay["playback_state"]
        assert playback["index"] == 1
        assert playback["current_track"]["id"] == album[1].entity_id
        assert playback["state"] == "STOPPED"
