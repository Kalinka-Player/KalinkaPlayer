"""Someone who has used the streamer for a while: the settings they changed
and everything they collected, made through the API on the version users have.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

import library
from queue_events import QueueEvents
from streamer import Streamer

#: Where the box reaches the test's network share: its own end of a tunnel.
SHARE_PORT = 1445
#: A key of the kind people entered before AcoustID accounts; AcoustID knows no such application.
LEGACY_ACOUSTID_KEY = "ReleaseTest0"

#: None of these is the default, and none depends on the machine.
SETTINGS: dict[str, Any] = {
    "base_config.server.service_name": "Release Test Streamer",
    "base_config.server.oobe_complete": True,
    "base_config.server.box_power_off_minutes": 45,
    "base_config.device_automation.auto_off_timeout_seconds": 120,
    "base_config.queue.keep_playing": False,
    "base_config.queue.tracks_per_source": 3,
    "base_config.search.ai_suggestions_limit": 15,
    "input_modules.localfiles.daily_rescan": False,
    "input_modules.localfiles.ai_search.enabled": True,
    "input_modules.localfiles.ai_search.mood.weight": 0.5,
    # Before 5.28.0 how long it takes depends on MusicBrainz's day. check_6_enrichment.py switches it on.
    "input_modules.localfiles.enricher.enabled": False,
    "input_modules.localfiles.enricher.concurrency": 4,
    "input_modules.localfiles.enricher.plugins.deezer.enabled": False,
}

RENDERER_SETTINGS = {
    "renderer.name": "Release Test Renderer",
    "output.session_start_volume_ceiling_percent": "100",
    "output.latency_ms": "200",
    "buffers.flac": "2048000",
    "core.output.replaygain": "album",
}

#: What a renderer converted DSD with until 0.24.0, when that became the server's work.
DSD_SETTINGS = {"output.dsd_pcm_rate": "2x", "output.dsd_filter": "30k", "output.dsd_gain_db": "0"}

EQ_NAME = "Release test curve"
_EQ_CURVE = "Filter 1: ON PK Fc 90.0 Hz Gain -3.0 dB Q 2.000\nFilter 2: ON HS Fc 9000 Hz Gain -1.5 dB\n"

FAVOURITE_TRACKS = ("Carrier", "夜の音", "Middle", "Contrapunctus 1")
QUEUED = ("Overture", "Layer Three", "Sideband", "Contrapunctus 2", "Closing")
QUEUE_PLACE = 2
COLLECTIONS = {
    "Evening": ("Aria", "Envelope", "Contrapunctus 1", "North"),
    "Поездка — road": ("West", "Ты и я", "Opening"),
}


@dataclass(frozen=True)
class Belongings:
    """What the owner has, as the version before the upgrade tells it."""

    server_id: str
    renderer_id: str
    track_ids: dict[str, str]
    favourite_album: str
    favourite_artist: str
    collections: dict[str, str]
    eq_profile: str

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False) + "\n")

    @classmethod
    def load(cls, path: Path) -> "Belongings":
        return cls(**json.loads(path.read_text()))


def share_source(password: str, username: str) -> dict[str, Any]:
    return {
        "id": "release-test-share",
        "kind": "smb",
        "location": {"host": "127.0.0.1", "port": SHARE_PORT, "path": "music"},
        "authentication": {"mode": "account", "username": username, "password": password},
    }


def music_sources(username: str, password: str) -> list[dict[str, Any]]:
    return [
        {"id": "media", "kind": "local", "location": {"path": library.MUSIC_DIR}},
        share_source(password, username),
    ]


def choose_output(streamer: Streamer, device: Optional[str]) -> None:
    """Have the streamer's own renderer play to ``device``, where one is to be chosen."""
    if device is not None:
        streamer.change_renderer(streamer.await_own_renderer()["renderer_id"], {"output.device": device})


def configure(streamer: Streamer, share_username: str, share_password: str, output_device: Optional[str] = None) -> str:
    """Change the settings and return the streamer's own renderer's id."""
    streamer.change_settings({
        **SETTINGS,
        "input_modules.localfiles.music_sources": music_sources(share_username, share_password),
        "input_modules.localfiles.enricher.plugins.acoustid.api_key": LEGACY_ACOUSTID_KEY,
    })
    # First, as another output resets how loud it may start.
    choose_output(streamer, output_device)
    renderer_id = streamer.await_own_renderer()["renderer_id"]
    profile = streamer.post("/dsp/profiles/rew", json={"name": EQ_NAME, "shared": _EQ_CURVE})
    known = streamer.renderer_settings(renderer_id)
    wanted = {**RENDERER_SETTINGS, **DSD_SETTINGS, "dsp.profile": profile["id"], "dsp.enabled": "true"}
    streamer.change_renderer(renderer_id, {path: value for path, value in wanted.items() if path in known})
    return renderer_id


def collect_things(streamer: Streamer, renderer_id: str) -> Belongings:
    """Mark favourites, make collections and leave a queue half played."""
    tracks = streamer.tracks()
    ids = {title: track["id"] for title, track in tracks.items()}
    favourite_album = tracks["Carrier"]["album"]["id"]
    favourite_artist = tracks["Contrapunctus 1"]["performer"]["id"]
    for entity_id in (*(ids[title] for title in FAVOURITE_TRACKS), favourite_album, favourite_artist):
        streamer.put(f"/favorite/add/{entity_id}")

    collections = {}
    for name, titles in COLLECTIONS.items():
        made = streamer.post("/collections", json={"name": name, "description": f"{len(titles)} tracks"})
        streamer.post(f"/collections/{made['id']}/entries", json={"items": [ids[title] for title in titles]})
        collections[name] = made["id"]

    streamer.put("/queue/clear")
    streamer.post("/queue/add", json=[ids[title] for title in QUEUED])
    streamer.put("/queue/mode", params={"repeat_all": True})
    with QueueEvents(streamer.base_url) as events:
        events.send("play", index=QUEUE_PLACE)
        events.await_playback("PLAYING", index=QUEUE_PLACE)
        streamer.await_position(2000, index=QUEUE_PLACE)
        events.send("stop")
        events.await_playback("STOPPED")

    return Belongings(
        server_id=streamer.get("/server/name")["server_id"],
        renderer_id=renderer_id,
        track_ids=ids,
        favourite_album=favourite_album,
        favourite_artist=favourite_artist,
        collections=collections,
        eq_profile=eq_profiles(streamer)[EQ_NAME],
    )


def eq_profiles(streamer: Streamer) -> dict[str, str]:
    """The equaliser curves on the streamer: id by name."""
    return {profile["label"]: profile["value"] for profile in streamer.get("/dsp/profiles")}
