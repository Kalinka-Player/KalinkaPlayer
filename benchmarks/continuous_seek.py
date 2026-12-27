"""Time an Open on the local control socket through the first HTTP audio block."""

import asyncio
import os
from pathlib import Path
import secrets
import resource
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import wave

import numpy as np
import requests
from websockets.asyncio.client import unix_connect

from kalinka_server.transcoder_proto import transcoder_pb2 as pb


def fixtures(root):
    samples = np.random.default_rng(11).integers(-32000, 32000, (44100 * 100, 2), dtype="<i2")
    with wave.open(str(root / "input.wav"), "wb") as f:
        f.setparams((2, 2, 44100, 0, "NONE", ""))
        f.writeframes(samples.tobytes())
    subprocess.run(["flac", "-fs", str(root / "input.wav")], check=True)
    n = 352800 * 100
    data = ((n + 4095) // 4096) * 8192
    with (root / "input.dsf").open("wb") as f:
        f.write(
            struct.pack(
                "<4sQQQ4sQ6IQII4sQ",
                b"DSD ",
                28,
                92 + data,
                0,
                b"fmt ",
                52,
                1,
                0,
                2,
                2,
                2822400,
                8,
                n * 8,
                4096,
                0,
                b"data",
                data + 12,
            )
        )
        f.write(np.random.default_rng(3).bytes(data))


def read_cost(pid):
    counts = Path(f"/proc/{pid}/io").read_text().splitlines()
    return int(counts[0].split()[1])


async def measure(root, sock, pid):
    music = "--music" in sys.argv
    async with unix_connect(str(sock), "ws://localhost/v1") as ws:

        async def receive():
            while True:
                event = pb.Envelope.FromString(await asyncio.wait_for(ws.recv(), 10))
                if (
                    event.WhichOneof("payload") != "failed"
                    or event.failed.stream_id == req.stream_id
                ):
                    return event

        port = (await receive()).ready.audio_port
        for name, rate in [("flac", 44100), ("flac", 48000), ("dsf", 176400)]:
            elapsed = [[], []]
            costs = [[], []]
            reserve = [[], []]
            for i in range(62):
                cmd = pb.Envelope()
                req = cmd.open
                req.stream_id = secrets.token_urlsafe(24)
                req.source.uri = os.environ.get("AUDIO_ROOT", root.as_uri()) + "/input." + name
                req.source.mime_type = "audio/" + name
                req.source.start_offset_ms = (90000 if i % 2 == 0 else 12000) + i
                req.output.media_type = "audio/wav"
                req.output.sample_rate_hz = rate
                if music:
                    req.playback.session = rate
                    req.playback.occurrence = 1
                    req.playback.generation = i + 1
                    req.output.media_type = "application/vnd.kalinka.music-pcm"
                before = read_cost(pid)
                start = time.perf_counter()
                await ws.send(cmd.SerializeToString())
                reply = await receive()
                if not reply.HasField("accepted"):
                    raise RuntimeError(f"Request {i} refused ({reply.WhichOneof('payload')})")
                accepted = reply.accepted
                result = await receive()
                if not result.HasField("opened"):
                    raise RuntimeError(f"Open {i} failed ({result.WhichOneof('payload')})")
                with requests.get(
                    f"http://127.0.0.1:{port}{accepted.path}", stream=True, timeout=10
                ) as r:
                    assert r.status_code == 200 and len(r.raw.read(4140)) == 4140
                    elapsed[i % 2].append(1000 * (time.perf_counter() - start))
                    if music:
                        width = result.opened.output_format.bits_per_sample // 8
                        count = (rate // 25) * width * result.opened.output_format.channels
                        assert len(r.raw.read(count)) == count
                        reserve[i % 2].append(1000 * (time.perf_counter() - start))
                    costs[i % 2].append(read_cost(pid) - before)
                    await ws.send(
                        pb.Envelope(close=pb.Close(stream_id=req.stream_id)).SerializeToString()
                    )
            for direction, values, reads, filled in zip(
                ("forward", "backward"), elapsed, costs, reserve
            ):
                print(
                    name,
                    rate,
                    direction,
                    "first/p50/p95 ms",
                    *[
                        round(v, 2)
                        for v in (
                            values[0],
                            statistics.median(values[1:]),
                            np.percentile(values[1:], 95),
                        )
                    ],
                    "median rchar KiB",
                    round(statistics.median(reads[1:]) / 1024),
                    "reserve p50/p95 ms",
                    [round(v, 2) for v in np.percentile(filled[1:], [50, 95])] if filled else [],
                    flush=True,
                )


async def main(root):
    fixtures(root)
    sock = root / "control.sock"
    with subprocess.Popen(
        [sys.argv[1], "--port", "0", "--socket", str(sock)], stdout=subprocess.DEVNULL
    ) as service:
        try:
            for _ in range(100):
                if sock.exists():
                    break
                await asyncio.sleep(0.02)
            await measure(root, sock, service.pid)
            status = Path(f"/proc/{service.pid}/status").read_text().splitlines()
            print(next(line for line in status if line.startswith("VmHWM:")))
        finally:
            service.terminate()
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    print("child CPU seconds (incl. FLAC fixture)", round(usage.ru_utime + usage.ru_stime, 3))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        asyncio.run(main(Path(os.environ.get("FIXTURE_DIR", work))))
