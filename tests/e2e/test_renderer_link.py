"""A renderer that drops off mid-track and comes back: still playing after a
lost link, or restarted with nothing playing."""

from __future__ import annotations

RENDERER_TIMEOUT_S = 30.0
SEEK_MS = 30_000


def test_a_renderer_back_from_a_lost_link_plays_on_in_its_session(
    renderer, events, play
):
    play()
    events.send("seek", position_ms=SEEK_MS)
    events.await_playback("PLAYING", index=0, from_ms=SEEK_MS)
    renderer.forget_sources()

    renderer.drop_link()
    events.await_playback("BUFFERING", index=0)
    renderer.reconnect()
    events.await_playback("PLAYING", index=0, from_ms=SEEK_MS)

    events.send("pause", paused=True)
    events.await_playback("PAUSED", index=0)
    # Checked after a round trip, so a source sent on reconnect has landed.
    assert renderer.sources.empty(), "the renderer was handed the track again"


def test_a_renderer_that_restarts_mid_track_picks_it_up_where_it_was(
    kalinka, album, renderer, events, play
):
    play(1)
    events.send("seek", position_ms=SEEK_MS)
    events.await_playback("PLAYING", index=1, from_ms=SEEK_MS)
    renderer.forget_sources()

    renderer.drop_link()
    events.await_playback("BUFFERING", index=1)
    renderer.reconnect(restarted=True)

    source = renderer.next_source(RENDERER_TIMEOUT_S)
    assert source.uri == f"{kalinka.base_url}{album[1].content_path}"
    assert source.start_offset_ms >= SEEK_MS
    events.await_playback("PLAYING", index=1, from_ms=SEEK_MS)
