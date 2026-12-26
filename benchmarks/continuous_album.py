"""Run the built service and export validated responses for the Chromium test."""

import asyncio
import os
from pathlib import Path
import random
import resource
import socket
import struct
import subprocess
import sys
import tempfile

import requests
from kalinka_plugin_sdk.transcoder import TranscodeOutput, TranscodeSource
from kalinka_server.media_formats import FLAC, MUSIC_PCM, OGG, WAV
from kalinka_server.transcoder_client import TranscoderClient
from kalinka_server.transcoder_proto import transcoder_pb2 as pb


def dsf(path, channels):
    n = len(channels[0])
    data = ((n + 4095) // 4096) * 8192
    with path.open("wb") as f:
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
        for at in range(0, n, 4096):
            for ch in channels:
                f.write(ch[at : at + 4096].ljust(4096, b"\0"))


def get(url, expected=200):
    with requests.get(url, timeout=10) as reply:
        assert reply.status_code == expected, reply.status_code
        return reply.content


def unpack(wire, epoch):
    magic, rate, channels, code, generation, first = struct.unpack_from("<8sIHHQQ", wire)
    assert (magic, rate, channels, code, generation) == (b"KALPCM2\0", 176400, 2, 2, epoch)
    pcm = bytearray()
    at = 32
    while True:
        frame, frames, count = struct.unpack_from("<QII", wire, at)
        assert frame == first + len(pcm) // 6 and count == 6 * frames
        at += 16
        if not frames:
            assert at == len(wire)
            return bytes(pcm)
        pcm.extend(wire[at : at + count])
        at += count


async def album(client, root, result):
    rng = random.Random(3)
    channels = [rng.randbytes(176400) for _ in range(2)]
    split = 20001
    dsf(root / "whole.dsf", channels)
    dsf(root / "first.dsf", [ch[:split] for ch in channels])
    dsf(root / "second.dsf", [ch[split:] for ch in channels])
    base = os.environ.get("AUDIO_ROOT", root.as_uri())
    first, second, whole = [
        TranscodeSource(f"{base}/{name}.dsf", "audio/dsd") for name in ("first", "second", "whole")
    ]
    reference = await client.open(whole, TranscodeOutput(WAV))
    pcm = (await asyncio.to_thread(get, reference.url))[44:]
    await reference.aclose()
    assert len(pcm) == 88200 * 6
    (result / "album.raw").write_bytes(pcm)
    vorbis = TranscodeOutput(OGG, sample_rate_hz=48000)
    encoded = await client.open(whole, vorbis)
    ogg = await asyncio.to_thread(get, encoded.url)
    await encoded.aclose()
    (result / "whole.ogg").write_bytes(ogg)
    remote = None
    if len(sys.argv) > 2:
        remote = socket.socket(fileno=int(sys.argv[2]))
        remote.settimeout(40)
        remote.sendall(b"ready")
    for epoch, mime in enumerate((MUSIC_PCM, FLAC, OGG), 1):
        if remote and await asyncio.to_thread(remote.recv, 1) != bytes([epoch]):
            raise RuntimeError("Unexpected reader")
        opening = await client.begin(
            first,
            vorbis if mime == OGG else TranscodeOutput(mime),
            playback=pb.Playback(session=7, generation=epoch, occurrence=23),
        )
        stream = await opening.opened()
        await stream.offer(23, 1, 24, second)
        job = await client.open(
            TranscodeSource(second.uri, second.mime_type, 10, 100, approximate_start=True),
            TranscodeOutput(WAV, sample_rate_hz=48000, channels=1, bits_per_sample=32),
        )
        analysis = asyncio.create_task(asyncio.to_thread(get, job.url))
        if remote:
            remote.sendall(stream.url.encode() + b"\n")
        else:
            reader = asyncio.create_task(asyncio.to_thread(get, stream.url))
        crossing = await asyncio.wait_for(stream.boundaries.get(), 5)
        boundary, frames = (2721, 24000) if mime == OGG else (10000, 88200)
        assert (crossing.after, crossing.occurrence, crossing.frame) == (23, 24, boundary)
        await stream.offer(24, 2)
        end = await asyncio.wait_for(stream.boundaries.get(), 5)
        assert (end.frame, end.occurrence) == (frames, 0)
        assert len(await analysis) == 44 + 4800 * 4
        await job.aclose()
        if remote:
            assert await asyncio.to_thread(remote.recv, 1) == b"!"
        else:
            wire = await reader
            if mime == MUSIC_PCM:
                assert unpack(wire, epoch) == pcm
            if mime == OGG:
                assert wire == ogg
            ext = {MUSIC_PCM: "pcm", FLAC: "flac", OGG: "ogg"}[mime]
            (result / f"album.{ext}").write_bytes(wire)
        await asyncio.to_thread(get, stream.url, 409)
        await stream.aclose()
        print(mime, "join", crossing.frame, "end", end.frame, "analysis frames", 4800)

    if remote:
        remote.close()


async def main(tmp, result):
    sock = tmp / "control.sock"
    binary = (
        Path(__file__).resolve().parents[1] / "packages/kalinka-transcoder/build/kalinka-transcoder"
    )
    with subprocess.Popen(
        [binary, "--socket", sock, "--port", "0", "--max-streams", "3"], stdout=subprocess.DEVNULL
    ) as service:
        client = TranscoderClient(sock)
        try:
            for _ in range(100):
                if sock.exists():
                    break
                await asyncio.sleep(0.02)
            await album(client, Path(os.environ.get("FIXTURE_DIR", tmp)), result)
        finally:
            await client.shutdown()
            service.terminate()
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    print(
        "transcoder peak KiB",
        usage.ru_maxrss,
        "CPU seconds",
        round(usage.ru_utime + usage.ru_stime, 3),
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        asyncio.run(main(Path(work), Path(sys.argv[1]) if len(sys.argv) > 1 else Path(work)))
