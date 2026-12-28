"""F, everything around the music, and H, the health of the box. The last file:
its checks restart the box and read what all the others left in the logs."""

from __future__ import annotations

import io
import re
import zipfile

import pytest

import library
from compare import damage, new_faults
from queue_events import QueueEvents
from streamer import Streamer
from subject import FRESH, RESTORED, UPGRADED, Subject, failed_units, read_state
from waiting import wait_until


@pytest.mark.item("F25", "The web player is served")
def test_the_web_player_is_served(streamer: Streamer):
    page = streamer.raw("GET", "/", follow_redirects=True)
    assert page.status_code == 200 and "flutter" in page.text
    # The app proper is in a folder named after its content, which the loader names.
    loader = streamer.raw("GET", "/flutter_bootstrap.js").text
    named = re.search(r'const bundle = new URL\("([^"]+)"', loader)
    assert named, "the loader names no folder"
    script = streamer.raw("GET", f"/{named[1]}main.dart.js")
    assert script.status_code == 200 and len(script.content) > 1_000_000


@pytest.mark.item("F26", "The Supervisor's page is served and knows the server")
def test_the_supervisor_answers(subject: Subject, streamer: Streamer):
    page = streamer.raw("GET", subject.machine.control_url)
    assert page.status_code == 200 and "<title>" in page.text
    info = streamer.raw("GET", f"{subject.machine.control_url}/info").json()
    assert info["server_id"] == streamer.get("/server/name")["server_id"]
    status = streamer.raw("GET", f"{subject.machine.control_url}/v1/status")
    assert status.status_code == 200, status.text


@pytest.mark.item("F27", "The bundled plugins are listed and none that is switched on has failed")
def test_the_plugins_are_well(streamer: Streamer):
    installed = streamer.get("/server/plugins")
    assert installed
    modules = streamer.get("/server/modules")
    states = {module["name"]: module.get("state") for module in modules["input_modules"] + modules["devices"]}
    assert {"localfiles", "jamendo", "bluetooth", "upnp", "musiccast"} <= set(states)
    # Jamendo has no key of its own on any new streamer.
    failed = {name for name, state in states.items() if state == "error"} - {"jamendo"}
    assert not failed, states


@pytest.mark.item("F28", "The release notes of the installed version are shown")
@pytest.mark.since("5.28.0")
def test_the_release_notes_are_there(streamer: Streamer):
    noted = {release["component"] for release in streamer.get("/server/release_notes")["releases"]}
    assert "server" in noted


@pytest.mark.item("F29", "Logs can be exported, and hold no password or key")
def test_logs_export_without_credentials(subject: Subject, streamer: Streamer):
    started = streamer.raw("POST", "/server/logs/export",
                           json={"lookback_seconds": 86400, "include_local_renderer": True})
    assert started.status_code in (200, 202), started.text
    wait_until(lambda: streamer.raw("HEAD", "/server/logs/export/download").status_code == 200, timeout=120,
               what="the logs to be collected", progress=lambda: str(streamer.get("/server/logs/export")))
    archive = zipfile.ZipFile(io.BytesIO(streamer.raw("GET", "/server/logs/export/download").content))
    text = b"\n".join(archive.read(name) for name in archive.namelist()).decode(errors="replace")
    assert text
    leaked = [number for number, credential in enumerate(subject.credentials) if credential in text]
    assert not leaked, "the exported logs hold a credential"


@pytest.mark.item("H1", "After a restart of the whole box, the queue is where it was and plays")
def test_the_box_restarts(subject: Subject, streamer: Streamer):
    titles = ("Carrier", "Layer Three", "Samples")
    ids = {title: track["id"] for title, track in streamer.tracks().items()}
    streamer.put("/queue/clear")
    streamer.post("/queue/add", json=[ids[title] for title in titles])
    with QueueEvents(streamer.base_url) as events:
        events.send("play", index=1)
        events.await_playback("PLAYING", index=1)
        events.send("stop")
        events.await_playback("STOPPED")
    subject.machine.reboot()
    streamer.await_own_renderer()
    with QueueEvents(streamer.base_url) as events:
        assert [track["title"] for track in events.replay["track_list"]] == list(titles)
        events.send("play")
        playing = events.await_playback("PLAYING")
        assert playing["index"] == 1
        if subject.sound is not None:
            subject.sound.await_pitch(library.tone(titles[1]).pitch)
        events.send("stop")
        events.await_playback("STOPPED")
    assert len(streamer.tracks()) == library.TRACK_COUNT


@pytest.mark.item("H2", "No service has failed, before or after the restart")
def test_no_unit_has_failed(subject: Subject):
    assert not failed_units(subject.machine)


@pytest.mark.item("H3", "No service logged an error while all this was done")
def test_no_service_logged_a_fault(subject: Subject):
    faults = subject.machine.faults(subject.log_cursor)
    assert not faults, "\n".join(faults)[:6000]


@pytest.mark.item("H3", "No service logged an error while all this was done")
@pytest.mark.stages(UPGRADED, FRESH, RESTORED)
def test_no_service_logged_a_new_fault(subject: Subject):
    """Tells a new fault from the ones the check above also finds before the upgrade."""
    if subject.known_faults is None:
        pytest.skip("the baseline was not checked, so what is new is unknown")
    faults = new_faults(subject.known_faults, subject.machine.faults(subject.log_cursor))
    assert not faults, "\n".join(faults)[:6000]


@pytest.mark.item("H4", "No password or key is in any log")
def test_no_log_holds_a_credential(subject: Subject):
    text = subject.machine.run("journalctl --no-pager -o cat", timeout=300)
    leaked = [number for number, credential in enumerate(subject.credentials) if credential in text]
    assert not leaked, "a log holds a credential"


@pytest.mark.item("H5", "The databases are still sound after all of it")
def test_the_databases_are_still_sound(subject: Subject):
    assert not damage(read_state(subject.machine))
