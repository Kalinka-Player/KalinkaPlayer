# kalinka-transcoder

A process that reads a track, converts it and serves the result over HTTP. It
runs the renderer's audio graph, so it decodes whatever the renderer decodes,
but has no sound card, no queue and nothing to do with gapless playback.

It runs on the server's own machine and registers with it at
`ws://<server>/transcoder/ws`, using the renderer's protocol
([`renderer.proto`](../kalinka-renderer/proto/kalinka/renderer/v1/renderer.proto)).
The server refuses a transcoder on any other machine, because it sends it the
accounts of network shares.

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

The server sends `TranscodeOpen`, and is told the path of the stream. Reading it
is a plain `GET`:

- Every `GET` runs its own graph on its own threads, from the start of the
  track. Streams share nothing, so a slow or broken source holds up only its
  own.
- The body is chunked, since its size is not known in advance, and byte ranges
  are not supported. The same transcode gives the same bytes every time. To
  seek, open another transcode at an offset.
- A source that cannot be read answers 502. One that fails midway ends the
  connection without the last chunk, so a client can tell it from the end.
- The stream port listens on localhost only, so nothing on another machine can
  read a stream.

Closing a transcode, or losing the server, cuts off its readers.

## Build and run

It needs the renderer's build packages, apart from ALSA's, and CMake 3.28. The
first build downloads libsmb2 and PFFFT.

```bash
make transcoder-build     # from the repository root
packages/kalinka-transcoder/build/kalinka-transcoder --server 127.0.0.1:8000
```

`--port` fixes the stream port, which is otherwise any free one, and
`--max-streams` how many streams run at once (8). `--help` lists the rest.

## Tests

```bash
ctest --test-dir packages/kalinka-transcoder/build
packages/kalinka-transcoder/scripts/test_smb.sh \
  packages/kalinka-transcoder/build/tests/kalinka-transcoder-tests
```

The second runs the SMB tests, which the first skips, against a Samba server in
podman.
