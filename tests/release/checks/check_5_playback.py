"""F, playback: what comes out of the sound card, and everything that steers it.

A made track is a tone of its own pitch, so these listen instead of believing
the player: "playing" has been reported over silence before.
"""

from __future__ import annotations

import pytest

import library
from queue_events import QueueEvents
from renderer import FakeRenderer
from sound import SoundCard
from streamer import SOURCE, Streamer
from waiting import wait_until

_PITCH = {tone.title: tone.pitch for tone in library.TONES} | dict(zip(library.CUE_TITLES, library.CUE_PITCHES))
_FORMATS = {
    "FLAC 44.1 kHz": "Carrier", "FLAC 96 kHz": "Ninety Six", "FLAC 192 kHz": "One Ninety Two", "MP3": "Layer Three",
    "Vorbis": "Floor Curve", "AAC": "Long Block", "WAV 48 kHz": "Samples", "DSD64": "Density", "cue sheet": "Middle",
}


@pytest.fixture(scope="module")
def ids(streamer: Streamer) -> dict[str, str]:
    return {title: track["id"] for title, track in streamer.tracks().items()}


@pytest.fixture
def play(streamer: Streamer, queue: QueueEvents, ids: dict[str, str]):
    """Queue the tracks of these titles and start the first."""

    def start(*titles: str) -> dict:
        streamer.post("/queue/add", json=[ids[title] for title in titles])
        queue.send("play", index=0)
        return queue.await_playback("PLAYING", index=0)

    return start


@pytest.mark.item("F13", "Every format plays, and what is heard is that track")
@pytest.mark.parametrize("title", _FORMATS.values(), ids=_FORMATS)
def test_every_format_plays(sound: SoundCard, play, title: str):
    play(title)
    sound.await_pitch(_PITCH[title])


@pytest.mark.item("F14", "Music on the network share plays")
def test_the_share_plays(streamer: Streamer, sound: SoundCard, play):
    play("Contrapunctus 1")
    streamer.await_position(3000)
    sound.await_sound()


@pytest.mark.item("F15", "Pause silences it and resume carries on; stop ends it")
def test_pause_resume_and_stop(sound: SoundCard, play, queue: QueueEvents):
    play("Carrier")
    sound.await_pitch(_PITCH["Carrier"])
    queue.send("pause", paused=True)
    paused = queue.await_playback("PAUSED", index=0)
    assert sound.falls_silent()
    queue.send("pause", paused=False)
    queue.await_playback("PLAYING", index=0, from_ms=paused["position"])
    sound.await_pitch(_PITCH["Carrier"])
    queue.send("stop")
    queue.await_playback("STOPPED")
    assert sound.falls_silent()


@pytest.mark.item("F16", "Seeking moves playback, in a whole file and within a cue sheet's track")
@pytest.mark.parametrize("title", ("Carrier", "Middle", "Density"))
def test_seeking_moves_playback(sound: SoundCard, play, queue: QueueEvents, title: str):
    play(title)
    queue.send("seek", position_ms=12_000)
    position = queue.await_playback("PLAYING", index=0, from_ms=12_000)["position"]
    assert position < 17_000
    sound.await_pitch(_PITCH[title])


@pytest.mark.item("F17", "Next, previous and the end of a track lead to the right one")
def test_the_queue_moves_on(sound: SoundCard, play, queue: QueueEvents):
    play("Carrier", "Layer Three", "Samples")
    sound.await_pitch(_PITCH["Carrier"])
    queue.send("next")
    queue.await_playback("PLAYING", index=1)
    sound.await_pitch(_PITCH["Layer Three"])
    queue.send("prev")
    queue.await_playback("PLAYING", index=0)
    sound.await_pitch(_PITCH["Carrier"])
    queue.send("seek", position_ms=(library.TRACK_SECONDS - 3) * 1000)
    queue.await_playback("PLAYING", index=1)
    sound.await_pitch(_PITCH["Layer Three"])


@pytest.mark.item("F18", "Tracks can be put into, moved within and taken out of the queue")
def test_the_queue_can_be_edited(streamer: Streamer, queue: QueueEvents, ids: dict[str, str]):
    def queued() -> list[str]:
        return [track["title"] for track in streamer.get("/queue/list", limit=50)["items"]]

    streamer.post("/queue/add", json=[ids["North"], ids["South"]])
    streamer.post("/queue/add", json=[ids["East"]], params={"index": 1})
    assert queued() == ["North", "East", "South"]
    streamer.put("/queue/move", params={"from_index": 2, "to_index": 0})
    assert queued() == ["South", "North", "East"]
    streamer.post("/queue/remove", params={"index": 1})
    assert queued() == ["South", "East"]
    streamer.post("/queue/replace", json=[ids["West"]])
    assert queued() == ["West"]


@pytest.mark.item("F19", "Repeat starts the queue again, and shuffle plays all of it once")
def test_repeat_starts_again(streamer: Streamer, sound: SoundCard, play, queue: QueueEvents):
    play("Carrier", "Layer Three")
    streamer.put("/queue/mode", params={"repeat_all": True})
    queue.send("next")
    queue.await_playback("PLAYING", index=1)
    queue.send("next")
    queue.await_playback("PLAYING", index=0)
    sound.await_pitch(_PITCH["Carrier"])


@pytest.mark.item("F19", "Repeat starts the queue again, and shuffle plays all of it once")
def test_shuffle_plays_everything_once(streamer: Streamer, play, queue: QueueEvents):
    titles = ("Carrier", "Layer Three", "Samples", "North", "South", "East")
    played = [play(*titles)["index"]]
    streamer.put("/queue/mode", params={"shuffle": True})
    while len(played) < len(titles):
        queue.send("next")
        index = played[-1]
        while index == played[-1]:
            index = queue.await_playback("PLAYING")["index"]
        played.append(index)
    assert sorted(played) == list(range(len(titles)))


@pytest.mark.item("F20", "Keep playing carries the queue on with music from the library")
def test_keep_playing_carries_on(streamer: Streamer, play, queue: QueueEvents):
    play("Aria")
    try:
        added = streamer.put("/queue/keep_playing", json={"enabled": True})["count"]
        assert added > 0
        assert streamer.get("/queue/list", limit=50)["total"] == 1 + added
    finally:
        streamer.put("/queue/keep_playing", json={"enabled": False})


@pytest.mark.item("F21", "The volume control changes how loud it is")
def test_the_volume_is_heard(streamer: Streamer, sound: SoundCard, play):
    volume = streamer.get("/device/get_volume")
    assert volume["supported"], volume
    original, top = volume["current_volume"], volume["max_volume"]

    def loudness_at(level: int) -> float:
        streamer.put("/device/set_volume", params={"volume": level})
        wait_until(lambda: streamer.get("/device/get_volume")["current_volume"] == level, timeout=10, interval=0.25,
                   what="the volume to change")
        start = sound.played()
        wait_until(lambda: sound.played() > start + 88200, timeout=15, interval=0.25, what="two seconds of sound")
        return float(abs(sound.samples(sound.played() - 22050, 22050)).max())

    try:
        play("Carrier")
        sound.await_pitch(_PITCH["Carrier"])
        loud, quiet = loudness_at(top), loudness_at(top // 2)
        assert 0 < quiet < loud * 0.8
    finally:
        streamer.put("/device/set_volume", params={"volume": original})


@pytest.mark.item("F22", "Playback moves to another renderer and back, from where it was")
def test_playback_moves_between_renderers(streamer: Streamer, sound: SoundCard, play, queue: QueueEvents):
    own = streamer.await_own_renderer()["renderer_id"]
    streamer.put("/renderer/active", json={"renderer_id": own})
    play("Carrier")
    streamer.await_position(4000)
    with FakeRenderer(streamer.base_url) as other:
        try:
            active = streamer.put("/renderer/active", json={"renderer_id": other.RENDERER_ID})
            assert active["renderer_id"] == other.RENDERER_ID
            source = other.next_source(20)
            assert source.start_offset_ms >= 3000
            assert f"/{SOURCE}/" in source.uri or "transcod" in source.uri
            assert sound.falls_silent()
        finally:
            streamer.put("/renderer/active", json={"renderer_id": own})
        queue.await_playback("PLAYING", index=0, from_ms=4000)
        sound.await_pitch(_PITCH["Carrier"])
    streamer.put("/renderer/active", json={"renderer_id": None})


@pytest.mark.item("F23", "A renderer setting takes effect, and the equaliser is heard")
def test_the_equaliser_is_heard(streamer: Streamer, sound: SoundCard, play, queue: QueueEvents):
    renderer = streamer.await_own_renderer()["renderer_id"]
    settings = streamer.renderer_settings(renderer)
    pitch = _PITCH["Carrier"]

    def loudness() -> float:
        start = sound.played()
        wait_until(lambda: sound.played() > start + 132300, timeout=20, interval=0.25, what="three seconds of sound")
        return float(abs(sound.samples(sound.played() - 22050, 22050)).max())

    try:
        streamer.change_renderer(renderer, {"dsp.enabled": "false"})
        play("Carrier")
        sound.await_pitch(pitch)
        flat = loudness()
        profile = streamer.post("/dsp/profiles/rew", json={
            "name": "Release test notch", "shared": f"Filter 1: ON PK Fc {pitch}.0 Hz Gain -12.0 dB Q 2.000\n"})
        streamer.change_renderer(renderer, {"dsp.profile": profile["id"], "dsp.enabled": "true"})
        sound.await_pitch(pitch)
        assert loudness() < flat * 0.5
    finally:
        streamer.change_renderer(renderer, {path: settings[path] for path in ("dsp.profile", "dsp.enabled")})


@pytest.mark.item("F24", "DSD and what the output cannot play are converted by the server")
@pytest.mark.since("5.28.0")
@pytest.mark.parametrize("title", ("Density", "One Ninety Two"))
def test_the_server_converts(sound: SoundCard, play, title: str):
    playing = play(title)
    assert playing["transcoded"], playing
    sound.await_pitch(_PITCH[title])
