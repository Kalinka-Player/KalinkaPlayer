"""Filling the queue: tracks added where they are asked for, and the whole
queue swapped for others, as the app's Play and Add do."""

from __future__ import annotations

from queue_events import QueueEvents


def _queued(kalinka) -> list[str]:
    return [track["id"] for track in kalinka.get("/queue/list", limit=50)["items"]]


def _replayed(kalinka) -> list[str]:
    """The queue as an app connecting now is told it."""
    with QueueEvents(kalinka.base_url) as events:
        return [track["id"] for track in events.replay["track_list"]]


def test_added_tracks_join_the_queue_where_they_are_put(kalinka, album):
    first, second, third = (track.entity_id for track in album)

    assert kalinka.post("/queue/add", json=[first, third])["count"] == 2
    assert kalinka.post("/queue/add", json=[second], params={"index": 1})["count"] == 1

    assert _queued(kalinka) == [first, second, third]
    assert _replayed(kalinka) == [first, second, third]


def test_replace_swaps_the_whole_queue_for_new_tracks(kalinka, album):
    first, second, third = (track.entity_id for track in album)
    kalinka.post("/queue/add", json=[first, second])

    assert kalinka.post("/queue/replace", json=[third, first])["count"] == 2

    assert _queued(kalinka) == [third, first]
    assert _replayed(kalinka) == [third, first]
