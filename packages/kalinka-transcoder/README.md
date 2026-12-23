# kalinka-transcoder

A process that reads a track, converts it and serves the result over HTTP. It
runs the renderer's audio graph, so it decodes whatever the renderer decodes,
but has no sound card, no queue and nothing to do with gapless playback.

It runs on the server's own machine, listens on `127.0.0.1:8010` and never calls
anyone: the server connects to it, and nothing on another machine can. It keeps
no name, state or settings. Its protocol is
[`transcoder.proto`](proto/kalinka/transcoder/v1/transcoder.proto), which shares
only the [description of audio](../kalinka-renderer/proto/kalinka/audio/v1/audio.proto)
with the renderer's.

## Sources and outputs

| | |
|---|---|
| Reads from | `http`, `https`, `file` and `smb` addresses, and MPEG-DASH over HTTP |
| Puts out | FLAC (16 or 24 bits) or WAV (16, 24 or 32 bits), mono or stereo |
| Converts | sample rate, bit depth, stereo to mono and back, DSD to PCM |

Whatever is not asked for stays as the source has it, and audio that needs no
converting comes out sample for sample. A track can start at an offset, or be
one stretch of a longer FLAC or WAV file.

## How a stream works

The server connects to `ws://127.0.0.1:8010/v1` and sends `Open` with a track.
The transcoder opens the source, starts decoding and buffering it, and answers
with the path of the stream, the formats going in and out, the duration and the
signal path: every step the samples are taken through. A source that cannot be
read or converted is refused, with the reason. Reading the stream is a plain
`GET`:

- The first `GET` takes the audio already buffered. Each later one runs the
  track from the start again, on a graph and threads of its own.
- Streams share nothing, so a slow or broken source holds up only its own.
- The body is chunked, since its size is not known in advance, and byte ranges
  are not supported. The same stream gives the same bytes every time. To seek,
  open another stream at an offset.
- A stream that fails midway ends without the last chunk, so a client can tell
  it from the end, and the server is told with `Failed`.

`Close` cuts off a stream's readers, and so does losing the server's connection.

## Build and run

It needs the renderer's build packages, apart from ALSA's, and CMake 3.28. The
first build downloads libsmb2 and PFFFT.

```bash
make transcoder-build     # from the repository root
packages/kalinka-transcoder/build/kalinka-transcoder
```

`--max-streams` sets how many streams may be open and unread, or being read, at
once (8). `--port` listens elsewhere, but the server looks on 8010 only. `--help`
lists the rest.

## Tests

```bash
ctest --test-dir packages/kalinka-transcoder/build
packages/kalinka-transcoder/scripts/test_smb.sh \
  packages/kalinka-transcoder/build/tests/kalinka-transcoder-tests
```

The second runs the SMB tests, which the first skips, against a Samba server in
podman.
