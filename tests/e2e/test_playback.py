"""Playing the queue on a renderer, driven as the app drives it: transport
commands over /queue/ws, and the playback state the renderer reports coming
back as events on the same socket."""

from __future__ import annotations

from waiting import wait_until

RENDERER_TIMEOUT_S = 30.0
SEEK_MS = 30_000
# How far the server may carry a reported position on before it says where
# playback is.
DRIFT_MS = 5_000


def test_play_hands_the_renderer_the_track_from_this_server(
    kalinka, album, renderer, play
):
    playing = play(1)

    assert playing["current_track"]["id"] == album[1].entity_id
    source = renderer.next_source(RENDERER_TIMEOUT_S)
    assert source.uri == f"{kalinka.base_url}{album[1].content_path}"
    assert playing["stream_url"] == source.uri
    assert kalinka.raw("GET", source.uri).content == album[1].path.read_bytes()


def test_pause_holds_the_track_and_resume_carries_on(events, play):
    play()

    events.send("pause", paused=True)
    paused = events.await_playback("PAUSED", index=0)
    events.send("pause", paused=False)
    events.await_playback("PLAYING", index=0, from_ms=paused["position"])


def test_seek_moves_playback_to_where_the_renderer_says_it_is(events, play):
    play()

    events.send("seek", position_ms=SEEK_MS)
    playing = events.await_playback("PLAYING", index=0, from_ms=SEEK_MS)
    assert playing["position"] < SEEK_MS + DRIFT_MS


def test_next_and_previous_move_through_the_queue(album, renderer, events, play):
    play()
    renderer.forget_sources()

    events.send("next")
    events.await_playback("PLAYING", index=1)
    assert renderer.next_source(RENDERER_TIMEOUT_S).uri.endswith(album[1].content_path)

    events.send("prev")
    events.await_playback("PLAYING", index=0)
    assert renderer.next_source(RENDERER_TIMEOUT_S).uri.endswith(album[0].content_path)


def test_stop_ends_playback_and_lets_the_renderer_go(renderer, events, play):
    play()

    events.send("stop")
    events.await_playback("STOPPED")
    wait_until(
        lambda: not renderer.in_session,
        timeout=RENDERER_TIMEOUT_S,
        what="the server to close the renderer's session",
    )
