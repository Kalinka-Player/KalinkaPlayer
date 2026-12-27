# kalinka-transcoder

The transcoder serves original SMB files, one continuous conversion for
compatible tracks and independent responses for analysis jobs. It shares
source nodes, decoders, `AudioStreamSwitcher` and the DSD processor with
the native renderer. Core chooses successors. The output owns the device
and its clock. See [continuous playback](../../docs/continuous-playback.md).

It runs on the server host. Core opens a local control connection and owns the
lifetime of every stream on it. The private protocol is
[`transcoder.proto`](proto/kalinka/transcoder/v1/transcoder.proto), which shares
only the [description of audio](../kalinka-renderer/proto/kalinka/audio/v1/audio.proto)
with the renderer's.

## Sources and outputs

| | |
|---|---|
| Reads from | `http`, `https`, `file` and `smb` addresses, and MPEG-DASH over HTTP |
| Puts out | Framed music PCM, FLAC (16 or 24 bits), WAV (16, 24 or 32 bits) or Ogg Vorbis (about 256 kbit/s), mono or stereo |
| Converts | sample rate, bit depth, stereo to mono and back, DSD to PCM |

Whatever is not asked for stays as the source has it, and audio that needs no
converting comes out sample for sample, except as Vorbis. A sample rate can be
fixed, an upper limit or one of a list. A track can start at an offset and stop
after a given length, and can be one stretch of a longer FLAC or WAV file. DSD
is converted with the same rate, filter and level choices as in the renderer.
The switcher joins decoded inputs before DSD conversion or resampling.
A continuous generation holds its output format, decimator, resampler, dither
position and encoder across compatible joins. PCM, FLAC and Ogg Vorbis
use one response each. Only the end of a run drains the encoder.

Analysis uses a separate stream for each fragment with its own offset and length. Each fragment starts with a fresh decoder and converter. An MP3 or Musepack file does not say where an offset is, so it is read up to there, an MP3 all the way through. For an MP3 the server can accept a start near the offset instead (`approximate_start`), and then only that part is read.

## How a stream works

The transcoder listens in two places:

- **A Unix socket for the server**, `/run/kalinka-transcoder/control.sock`. Share
  passwords are sent over it and files are read for whoever is connected, so only
  the user the transcoder runs as, and root, can use it. The server has to run
  as that user.
- **An HTTP port for the audio**, 8010, on every address of the machine, for a
  renderer to read from directly. It serves open streams to whoever knows their
  unguessable path, and nothing else. A firewall has to let it through.

Core connects over WebSocket at `/v1` and checks `Ready.protocol == 2`.

### SMB passthrough

Core sends `Open` with a whole SMB source and `smb_passthrough = true`,
omitting output and playback settings. One slot holds a file connection.
`Accepted` provides the HTTP path. `Opened` reports the original media type.
No decoder or encoder runs. HEAD reports the length. GET returns the file
or one requested byte range, including suffix and open-ended ranges. Each
read batches up to four 64 KiB SMB requests. Concurrent HTTP requests share
the handle and a stalled HTTP writer releases it between batches.

The renderer uses the same path for seeks and owns track transitions.
Closing the route or disconnecting Core cancels readers. A route without
a GET expires after 30 seconds.

### Audio conversion

Core sends `Open` with a source and output. The transcoder answers `Accepted` at once with the path of the stream,
which can be read from then on: a reader who comes early waits. It opens the
source, starts decoding and buffering it, and answers `Opened` with the formats
going in and out, the duration and the signal path: every step the samples are
taken through, then the stream as it is sent. A source that cannot be read or
converted is refused, with the reason. Reading the stream is a plain
`GET`:

- A playback generation admits a single reader. A second GET returns 409.
  Core follows each `Successor` with the next decision after `Boundary`.
  An empty successor ends the run. `Hold` pauses or resumes production.
- A standalone conversion has independent source, interval and output settings.
  Each additional reader of that job requires its own free conversion slot.
- HTTP/1.1 bodies use chunked transfer without ranges. A seek opens a fresh
  reader at byte zero. The converter resolves the requested output frame and
  sends only the suffix. `Opened` omits the last allowed offset on unseekable
  sources.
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
once (8 by default). Each prefetched decoder also occupies one slot. With one
slot the producer replaces the decoder at the join. `--port` serves the audio elsewhere, which the server is told.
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
