# kalinka-transcoder

A process that reads a track, converts it and serves the result over HTTP. It
runs the renderer's audio graph, so it decodes whatever the renderer decodes,
but has no sound card, no queue and nothing to do with gapless playback.

It runs on the server's own machine and never calls anyone: the server connects
to it. It keeps no name, state or settings. Its protocol is
[`transcoder.proto`](proto/kalinka/transcoder/v1/transcoder.proto), which shares
only the [description of audio](../kalinka-renderer/proto/kalinka/audio/v1/audio.proto)
with the renderer's.

## Sources and outputs

| | |
|---|---|
| Reads from | `http`, `https`, `file` and `smb` addresses, and MPEG-DASH over HTTP |
| Puts out | FLAC (16 or 24 bits), WAV (16, 24 or 32 bits) or Ogg Vorbis (about 256 kbit/s), mono or stereo |
| Converts | sample rate, bit depth, stereo to mono and back, DSD to PCM |

Whatever is not asked for stays as the source has it, and audio that needs no
converting comes out sample for sample, except as Vorbis. A sample rate can be
fixed, an upper limit or one of a list. A track can start at an offset and stop
after a given length, and can be one stretch of a longer FLAC or WAV file. DSD
is converted with the same rate, filter and level choices as in the renderer.
All of this is asked for per track, and nothing is kept between tracks.

To take a few fragments of a track, for analysis, the server opens a stream for each, with an offset and a length. They decode side by side, and none reads much more of the source than its own part. An MP3 or Musepack file does not say where an offset is, so it is read up to there, an MP3 all the way through. For an MP3 the server can accept a start near the offset instead (`approximate_start`), and then only that part is read.

## How a stream works

The transcoder listens in two places:

- **A Unix socket for the server**, `/run/kalinka-transcoder/control.sock`. Share
  passwords are sent over it and files are read for whoever is connected, so only
  the user the transcoder runs as, and root, can use it. The server has to run
  as that user.
- **An HTTP port for the audio**, 8010, on every address of the machine, for a
  renderer to read from directly. It serves open streams to whoever knows their
  unguessable path, and nothing else. A firewall has to let it through.

The server connects to the socket (WebSocket, path `/v1`) and sends `Open` with a
track. The transcoder answers `Accepted` at once with the path of the stream,
which can be read from then on: a reader who comes early waits. It opens the
source, starts decoding and buffering it, and answers `Opened` with the formats
going in and out, the duration and the signal path: every step the samples are
taken through, then the stream as it is sent. A source that cannot be read or
converted is refused, with the reason. Reading the stream is a plain
`GET`:

- The first `GET` takes the audio already buffered. Each later one runs the
  track from the start again, on a graph and threads of its own.
- Streams share nothing, so a slow or broken source holds up only its own.
- The body is chunked, since its size is not known in advance, and byte ranges
  are not supported. The same stream gives the same bytes every time. To seek,
  open another stream at an offset, up to the last one `Opened` names; it names
  none for a source that cannot be sought.
- A stream nobody reads within 30 seconds of being opened is closed, and the
  server is told with `Failed`, so a forgotten one does not keep its place.
- A stream that fails midway ends without the last chunk, so a client can tell
  it from the end, and the server is told with `Failed`.

`Close` cuts off a stream's readers, and so does losing the server's connection.

## Install

`install-release.sh` installs it beside the server, from the
`kalinka-transcoder-v*` releases: a deb for Debian 13, 64-bit Raspberry Pi OS or
Ubuntu 26.04. There is an rpm for Fedora 44 too. Either runs it as
`kalinka-transcoder.service`, under the server's own user, `kalusr`.
`make transcoder-deb` and `make transcoder-rpm` build a package for the system
they run on.

## Build and run

It needs the renderer's build packages, apart from ALSA's, and CMake 3.28. The
first build downloads libsmb2 and PFFFT.

```bash
make transcoder-build     # from the repository root
packages/kalinka-transcoder/build/kalinka-transcoder
```

`--max-streams` sets how many streams may be open and unread, or being read, at
once (8). `--port` serves the audio elsewhere, which the server is told.
`--socket` listens elsewhere, but the server looks only in the place above, under
`$KALINKA_PREFIX` when that is set. `--help` lists the rest.

## Tests

```bash
ctest --test-dir packages/kalinka-transcoder/build
packages/kalinka-transcoder/scripts/test_smb.sh \
  packages/kalinka-transcoder/build/tests/kalinka-transcoder-tests
```

The second runs the SMB tests, which the first skips, against a Samba server in
podman.
