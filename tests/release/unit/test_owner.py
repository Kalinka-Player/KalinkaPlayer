"""How the owner sets a streamer up."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Mapping

import owner

_RENDERER_SETTINGS = Path(__file__).parents[3] / "packages/kalinka-renderer/src/player/NativePlayer.cpp"


class _Streamer:
    def __init__(self) -> None:
        self.changed: dict[str, str] = {}

    def await_own_renderer(self) -> dict:
        return {"renderer_id": "own"}

    def change_renderer(self, renderer_id: str, changes: Mapping[str, str]) -> None:
        assert renderer_id == "own"
        self.changed.update(changes)


def test_the_output_is_chosen_by_the_name_the_renderer_gives_that_setting():
    streamer = _Streamer()
    owner.choose_output(streamer, "hw:CARD=Loopback,DEV=0")
    assert list(streamer.changed.values()) == ["hw:CARD=Loopback,DEV=0"]
    assert set(streamer.changed) <= set(re.findall(r'set_path\("([^"]+)"\)', _RENDERER_SETTINGS.read_text()))


def test_the_output_a_box_comes_with_is_left_alone():
    streamer = _Streamer()
    owner.choose_output(streamer, None)
    assert not streamer.changed
