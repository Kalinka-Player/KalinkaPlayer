"""The simulated player on its own, as a renderer other than the demo output
holds it: states go to whoever owns it, with no session or pool in between.
What it plays and when is covered through the demo output."""

from __future__ import annotations

from typing import Any

from kalinka_server.renderer_proto import renderer_pb2 as pb
from kalinka_server.renderer_state import StateChange
from kalinka_server.simulated_player import SimulatedPlayer
from tests.test_demo_renderer import ManualClock


def _player() -> tuple[SimulatedPlayer, list[tuple[StateChange, Any]], ManualClock]:
    reported: list[tuple[StateChange, Any]] = []
    clock = ManualClock()
    player = SimulatedPlayer(
        lambda change, message: reported.append((change, message)),
        {"1": 5000}.get,
        clock,
    )
    return player, reported, clock


def _enqueue(player: SimulatedPlayer, token: str) -> None:
    command = pb.Command()
    command.enqueue_source.source.uri = f"http://x/{token}"
    command.enqueue_source.source.source_token = token
    player.apply(command)


def test_every_state_goes_to_its_owner():
    player, reported, _clock = _player()
    _enqueue(player, "1")
    assert [change for change, _ in reported] == [
        StateChange.SOURCE,
        StateChange.PLAYBACK,
        StateChange.PLAYBACK,
    ]
    assert [m.state for c, m in reported if c is StateChange.PLAYBACK] == [
        pb.PLAYBACK_STATE_PREPARING,
        pb.PLAYBACK_STATE_PLAYING,
    ]


def test_volume_and_snapshot_requests_are_left_to_its_owner():
    player, reported, _clock = _player()
    _enqueue(player, "1")
    reported.clear()

    player.apply(pb.Command(set_volume=pb.SetVolume(percent=10)))
    player.apply(pb.Command(request_snapshot=pb.RequestSnapshot()))
    assert reported == []
    snapshot = player.snapshot()
    assert snapshot.playback_state == pb.PLAYBACK_STATE_PLAYING
    assert not snapshot.HasField("volume")


def test_a_reset_stops_everything_without_a_word():
    player, reported, clock = _player()
    _enqueue(player, "1")
    reported.clear()

    player.reset()
    assert reported == []
    assert clock.pending == []
    assert player.snapshot().playback_state == pb.PLAYBACK_STATE_STOPPED
