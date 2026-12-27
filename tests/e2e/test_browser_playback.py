"""Exercise the compiled companion web application on the real server."""

import json
import math
import os
import statistics
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.request import urlopen

import pytest
from websockets.sync.client import connect

from music import TRACK_SECONDS
from waiting import wait_until


def _tab(profile):
    port = (profile / "DevToolsActivePort").read_text().splitlines()[0]
    with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as reply:
        pages = json.load(reply)
    return connect(next(p["webSocketDebuggerUrl"] for p in pages if p["type"] == "page"))


def _evaluate(tab, script):
    tab.send(
        json.dumps(
            {
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {"expression": script, "awaitPromise": True, "returnByValue": True},
            }
        )
    )
    while True:
        reply = json.loads(tab.recv(timeout=60))
        if "id" in reply:
            result = reply["result"]
            if "exceptionDetails" in result:
                raise AssertionError(result["result"]["description"])
            return result["result"].get("value")


def _resource_counts(pid):
    proc = Path("/proc") / str(pid)
    stat = (proc / "stat").read_text().split()
    cpu = (int(stat[13]) + int(stat[14])) / os.sysconf("SC_CLK_TCK")
    reads = int((proc / "io").read_text().splitlines()[0].split()[1])
    peak = next(
        line for line in (proc / "status").read_text().splitlines() if line.startswith("VmHWM:")
    )
    return cpu, reads, int(peak.split()[1])


def _report(marks, start, end):
    cpu, reads, _ = start
    print(
        "service CPU seconds",
        round(end[0] - cpu, 3),
        "rchar KiB",
        (end[1] - reads) // 1024,
        "peak RSS KiB",
        end[2],
        "marker underruns",
        sum(row["underruns"] for row in marks),
    )
    for target in sorted({row["target"] for row in marks}):
        first, *warm = [row for row in marks if row["target"] == target]
        print("target ms", target, "first presentation ms", first["presented"])
        if warm:
            for field in ("visible", "decoded", "presented", "gap", "observed"):
                times = sorted(
                    row["presented"] - row["cut"] if field == "gap" else row[field]
                    for row in warm
                    if field != "gap" or "cut" in row
                )
                if not times:
                    continue
                print(
                    field,
                    len(times),
                    "ms p50 / p95",
                    round(statistics.median(times), 2),
                    round(times[math.ceil(0.95 * len(times)) - 1], 2),
                )


@contextmanager
def _browser(
    kalinka, album, tmp_path, bundle, trace=None, *, mode="enabled", transport="wav", rate=None
):
    web = kalinka.prefix / "usr/share/kalinka-web"
    web.parent.mkdir(parents=True, exist_ok=True)
    web.symlink_to(Path(bundle).resolve())
    binary = kalinka.repo_root / "packages/kalinka-transcoder/build/kalinka-transcoder"
    sock = kalinka.prefix / "run/kalinka-transcoder/control.sock"
    sock.parent.mkdir(parents=True, exist_ok=True)

    def connections():
        return sum("Connected to the transcoder" in msg for _, msg in kalinka.log_records())

    before = connections()
    with ExitStack() as resources:
        resources.callback(web.unlink)
        service = resources.enter_context(
            subprocess.Popen([binary, "--socket", sock, "--port", "0"])
        )
        resources.callback(service.terminate)
        browser = resources.enter_context(
            subprocess.Popen(
                [
                    os.environ.get("CHROME_EXECUTABLE", "chromium"),
                    "--headless",
                    *(["--remote-debugging-port=0"] if trace else []),
                    "--mute-audio",
                    "--disable-background-networking",
                    "--no-first-run",
                    "--autoplay-policy=no-user-gesture-required",
                    f"--user-data-dir={tmp_path / 'browser'}",
                    kalinka.base_url,
                ],
                stderr=subprocess.DEVNULL,
            )
        )
        resources.callback(browser.terminate)

        def active():
            return kalinka.get("/renderer/active").get("renderer_id")

        wait_until(active, timeout=25, what="the browser to register")
        renderer = active()
        wait_until(
            lambda: connections() > before,
            timeout=12,
            what="Core to connect to the transcoder",
        )
        changes = {"core.transcoder.mode": mode, "core.transcoder.format": transport}
        if rate:
            changes["core.transcoder.sample_rate"] = rate
        if os.getenv("KALINKA_SEEK_DSD"):
            changes["core.transcoder.dsd_gain_db"] = "0"
        kalinka.put(f"/renderer/{renderer}/config", json={"changes": changes})
        kalinka.post("/queue/add", json=[track.entity_id for track in album])
        tab = None
        if trace:
            tab = resources.enter_context(_tab(tmp_path / "browser"))
            _evaluate(tab, Path(__file__).with_name("browser_seek.js").read_text())
        yield service, tab


@pytest.mark.skipif(
    not os.getenv("KALINKA_CACHED_BROWSER_BUILD"), reason="requires an old web bundle"
)
def test_cached_browser_formats_and_offline_direct_play(kalinka, album, events, tmp_path):
    with _browser(kalinka, album, tmp_path, os.environ["KALINKA_CACHED_BROWSER_BUILD"]) as app:
        service, _ = app
        events.send("play", index=0)
        playing = events.await_playback("PLAYING", index=0)
        assert playing["transcoded"]["mime_type"] in {"audio/wav", "audio/flac"}
        assert playing["stream_url"] is None
        events.send("seek", position_ms=12000)
        events.await_playback("PLAYING", index=0, from_ms=12000)
        events.send("stop")
        events.await_playback("STOPPED")
        service.terminate()
        service.wait(timeout=5)
        events.send("play", index=1)
        direct = events.await_playback("PLAYING", index=1)
        assert not direct["transcoded"]
        events.send("stop")
        events.await_playback("STOPPED")


@pytest.mark.skipif(
    not os.getenv("KALINKA_BROWSER_BUILD") or not os.getenv("KALINKA_SEEK_DSD"),
    reason="requires the web bundle and a DSD album",
)
def test_browser_explains_disabled_dsd_conversion(kalinka, album, events, tmp_path):
    with _browser(kalinka, album, tmp_path, os.environ["KALINKA_BROWSER_BUILD"], mode="disabled"):
        events.send("play", index=0)
        until = time.monotonic() + 10
        unavailable = []
        while True:
            event = events._receive(until - time.monotonic())
            if event.get("event_type") == "track_unavailable":
                unavailable.append(event["index"])
            if event.get("event_type") == "playback_error":
                assert "cannot play DSD" in event["message"]
                assert "Automatic" in event["message"]
                break
        assert unavailable == list(range(len(album)))


@pytest.mark.skipif(
    not os.getenv("KALINKA_BROWSER_BUILD") or not os.getenv("KALINKA_SEEK_SMB")
    or os.getenv("KALINKA_SEEK_DSD"),
    reason="requires the web bundle and a shared FLAC album",
)
@pytest.mark.parametrize("mode", ["automatic", "disabled"])
def test_direct_smb_browser_seek(kalinka, album, events, tmp_path, mode):
    with _browser(kalinka, album, tmp_path, os.environ["KALINKA_BROWSER_BUILD"], mode=mode):
        events.send("play", index=0)
        start = events.await_playback("PLAYING", index=0, timeout=10)
        assert not start["transcoded"] and start["stream_url"] is None
        for target in (37000, 12000, (TRACK_SECONDS - 2) * 1000):
            events.send("seek", position_ms=target)
            playing = events.await_playback("PLAYING", index=0, from_ms=target)
            assert playing["play_id"] == start["play_id"]
            assert not playing["transcoded"] and playing["stream_url"] is None
        second = events.await_playback("PLAYING", index=1, timeout=10)
        assert not second["transcoded"] and second["stream_url"] is None
        events.send("stop")
        events.await_playback("STOPPED")


@pytest.mark.skipif(
    not os.getenv("KALINKA_BROWSER_BUILD") or os.getenv("KALINKA_SEEK_DSD"),
    reason="requires the web bundle and FLAC fixture",
)
@pytest.mark.parametrize("rate", ["source", "match_output"])
def test_flac_follows_the_browser_rate_setting(kalinka, album, events, tmp_path, rate):
    with _browser(
        kalinka, album, tmp_path, os.environ["KALINKA_BROWSER_BUILD"], transport="flac", rate=rate
    ):
        events.send("play", index=0)
        start = events.await_playback("PLAYING", index=0, timeout=10)
        info = start["audio_info"]
        device = info["output"]["sample_rate"]
        assert device > 0
        if rate == "match_output" and device != 44100:
            assert start["transcoded"]["sample_rate"] == device
            steps = info["output"]["signal_path"]["steps"]
            assert [s["kind"] for s in steps if s["kind"] in ("resample", "encode", "decode")] == [
                "resample", "encode", "decode",
            ]
        else:
            assert not start["transcoded"]
            assert (info["sample_rate"], info["bits_per_sample"], info["channels"]) == (44100, 16, 2)
        events.send("seek", position_ms=12000)
        resumed = events.await_playback("PLAYING", index=0, from_ms=12000)
        assert resumed["play_id"] == start["play_id"]
        assert resumed["audio_info"]["sample_rate"] == 44100
        events.send("stop")
        events.await_playback("STOPPED")


@pytest.mark.skipif(not os.getenv("KALINKA_BROWSER_BUILD"), reason="requires the web bundle")
@pytest.mark.parametrize(
    "transport",
    [os.getenv("KALINKA_SEEK_FORMAT", "wav")]
    if os.getenv("KALINKA_SEEK_TRACE") or os.getenv("KALINKA_SEEK_FORMAT")
    else ["wav", "flac", "vorbis"],
)
def test_processed_browser_seek(kalinka, album, events, tmp_path, transport):
    trace = os.getenv("KALINKA_SEEK_TRACE")
    rate = os.getenv("KALINKA_SEEK_RATE")
    if not rate and transport == "flac" and not os.getenv("KALINKA_SEEK_DSD"):
        rate = "48000"
    with _browser(
        kalinka, album, tmp_path, os.environ["KALINKA_BROWSER_BUILD"], trace,
        transport=transport, rate=rate,
    ) as (service, tab):
        events.send("play", index=0)
        start = events.await_playback("PLAYING", index=0, timeout=10)
        assert start["transcoded"] and start["stream_url"] is None
        expected = {
            "flac": "audio/flac",
            "vorbis": "audio/ogg",
            "wav": "application/vnd.kalinka.music-pcm",
        }[transport]
        assert start["transcoded"]["mime_type"] == expected
        steps = start["audio_info"]["output"]["signal_path"]["steps"]
        handoff = ["sent"] if transport == "wav" else ["sent", "decode"]
        assert [step["kind"] for step in steps[-len(handoff):]] == handoff
        encoders = [step for step in steps if step["kind"] == "encode"]
        assert len(encoders) == int(transport != "wav")
        if encoders:
            assert encoders[0]["bit_perfect"] == (transport == "flac")
        if transport == "vorbis":
            assert "lossy" in encoders[0]["summary"]
            assert start["transcoded"]["audio_codec"] == "vorbis"
            assert not start["transcoded"].get("bits_per_sample")
            assert start["transcoded"]["sample_rate"] <= 48000
        if rate:
            expected_rate = min(int(rate), 48000) if transport == "vorbis" else int(rate)
            assert start["transcoded"]["sample_rate"] == expected_rate
        repeats = int(os.getenv("KALINKA_SEEK_REPEATS", "1"))
        if trace:
            forward = [90000, 12000, 65000] if os.getenv("KALINKA_SEEK_RAPID") else [37000]
            targets = [forward, [12000]] * repeats
            before = _resource_counts(service.pid)
            marks = _evaluate(tab, f"seekProbe({json.dumps(targets)})")
            after = _resource_counts(service.pid)
            Path(trace).write_text(json.dumps(marks, indent=2))
            _report(marks, before, after)
            for mark in marks:
                assert mark["sample"] == {12000: 2, 37000: 3, 65000: 4}[mark["target"]]
                assert not mark["zero"] and not mark["wrong"]
                events.await_playback("PLAYING", index=0, from_ms=mark["target"], timeout=2)
        for target in [37000, 12000] * (0 if trace else repeats) + [(TRACK_SECONDS - 2) * 1000]:
            sent = time.monotonic()
            events.send("seek", position_ms=target)
            seen = []
            while True:
                event = events._receive(5 - (time.monotonic() - sent))
                if event.get("event_type") != "state_changed":
                    continue
                state = event["state"]
                assert state["transcoded"] == start["transcoded"]
                assert state["audio_info"]["output"]["signal_path"]["steps"] == steps
                seen.append((state["state"], state["position"], time.monotonic() - sent))
                if state["state"] == "PLAYING" and state["position"] >= target:
                    break
            assert all(
                ms >= target and status in ("BUFFERING", "PLAYING") for status, ms, _ in seen
            )
            assert state["play_id"] == start["play_id"]
            polled = kalinka.get("/queue/state")
            assert polled["play_id"] == start["play_id"]
            assert target <= polled["position"] < target + 1000
            visible = next(delay for _, ms, delay in seen if ms >= target)
            print(
                "target",
                target,
                "visible",
                round(visible * 1000, 2),
                "playing",
                round(seen[-1][2] * 1000, 2),
                "zero",
                any(ms == 0 for _, ms, _ in seen),
                flush=True,
            )
        joined = events.await_playback("PLAYING", index=1, timeout=6)
        assert joined["play_id"] != start["play_id"]
        assert joined["position"] < 500
        assert joined["audio_info"]["output"]["signal_path"]["steps"] == steps
        events.send("pause", paused=True)
        events.await_playback("PAUSED", index=1)
        events.send("seek", position_ms=12000)
        held = events.await_playback("PAUSED", index=1, from_ms=12000)
        assert (held["play_id"], held["position"]) == (joined["play_id"], 12000)
        assert kalinka.get("/queue/state")["position"] == 12000
        events.send("pause", paused=False)
        resumed = events.await_playback("PLAYING", index=1, from_ms=12000)
        assert resumed["play_id"] == joined["play_id"]
        assert resumed["audio_info"]["output"]["signal_path"]["steps"] == steps
        events.send("stop")
        events.await_playback("STOPPED", timeout=5)
