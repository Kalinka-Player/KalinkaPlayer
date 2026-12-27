# Continuous server playback

## Playback paths

The client sends Play to Python Core. Core asks the source plugin for the
track, checks the selected renderer’s capabilities and conversion settings,
then gives that renderer a URL to read. The browser can fill both the client
and renderer roles. A phone controlling a native renderer only fills the
client role.

```mermaid
flowchart TB
    UI["Client · playback controls"]
    Core["Python Core · server<br/>Queue and routing"]
    Source["Music source<br/>Library or provider"]
    Convert["C++ service · server<br/>SMB passthrough or conversion"]
    Play["Active renderer<br/>Playback clock and volume"]
    Out["Native ALSA → DAC<br/>or browser Web Audio"]
    UI <-.->|Commands and state| Core
    Core <-.->|URL and position| Play
    Core <-.->|Tracks and boundaries| Convert
    Source -->|Direct HTTP| Play
    Source -->|File, SMB or HTTP| Convert
    Convert -->|Original bytes or converted audio| Play
    Play --> Out
```

Dotted lines carry control and feedback. Solid arrows follow audio. The
renderer pulls **one** of the two paths. A library file can come from the
server’s content endpoint even when the transcoder is idle. For converted
playback the renderer reads the transcoder’s HTTP response. SMB credentials
stay on the server. The examples assume a renderer that supports continuous
playback for the selected format. Older clients can still play individual tracks.

| Example | Server work | Renderer work | Track A → B |
| --- | --- | --- | --- |
| Direct local FLAC | Core supplies the original file URL and queues B. | Fetch and decode each file, then switch locally. | The renderer joins the two sources when possible. |
| Direct SMB | The C++ service serves HTTP byte ranges of the original file. | Decode, seek and switch files locally. | Core gives the renderer a file URL per track. |
| DSD → PCM | The transcoder reads DSF, filters and decimates DSD, applies the DSD gain and adjusts the rate if needed. | Unpack PCM records and play the samples. | One continuous converter preserves its filter history and phase. |
| Converted FLAC | The transcoder encodes the resulting PCM as lossless FLAC. | Decode FLAC back to the PCM the encoder received. | One encoder and one response span compatible tracks. |
| Ogg Vorbis | The transcoder converts to PCM at up to 48 kHz and encodes it as lossy Vorbis. | Decode one Ogg stream to PCM. | One encoder, one Ogg logical stream and one response span compatible tracks. |

**Conversion and transport are separate choices.** For example, the same
DSD album can travel as framed PCM or compressed FLAC. FLAC preserves the
converted PCM exactly. It cannot restore the original DSD. Vorbis usually
saves more bandwidth by discarding information. Selecting FLAC for a file
that already plays directly as FLAC offers no inherent bandwidth saving.

For a 44.1 kHz FLAC track and a 48 kHz browser, **Enabled → FLAC** has two
distinct choices. **Up to the output’s rate** leaves the original FLAC
intact and the browser resamples to 48 kHz. **Match the output’s rate**
resamples on the server and sends 48 kHz FLAC. A CUE track can take the
same direct path when the browser can decode its frame range. A renderer
that cannot enforce those boundaries still receives just the selected track.

**Automatic** prefers direct playback when the source and output allow it.
A native renderer can send supported DSD to its DAC natively or as DoP. The
browser requires DSD conversion. To choose FLAC or Vorbis for conversion,
use **Enabled** and a renderer that supports the format. **Direct output**
is a separate restriction that forbids DSD-to-PCM conversion and lossy
re-encoding. See [routing rules](architecture.md#where-the-audio-comes-from).

The active renderer owns the playback clock and output volume. Native
playback also applies enabled room filters, EQ and speaker routing locally.
The browser schedules decoded buffers on its Web Audio clock.

The native renderer and transcoder share `AudioStreamSwitcher`. For direct
playback the renderer switches between decoded files before its DSP stage.
For converted playback the transcoder switches the decoded inputs before
DSD conversion, resampling and encoding. A switch leaves those stages running.
The renderer sees one stream and retains its own DSP history.

The signal path starts with the source format. Core combines the server’s
conversion, optional encoding and delivery steps with the renderer’s DSP
and output details. FLAC preserves the encoder input. Vorbis is marked
lossy and shows its approximate bitrate. The path reports a bit depth for
PCM and FLAC only. A renderer with a known set of accepted rates must
accept at least one rate up to 48 kHz for Vorbis. Core otherwise checks
FLAC and WAV support before falling back to normal direct-play policy.

### Direct SMB playback

For a shared FLAC file that the output supports, the path is
**NAS → C++ SMB reader → HTTP byte ranges → renderer’s FLAC decoder**.
The same path preserves a DSF file for a native DSD or DoP output.
Core resolves the share and passes the credentials over the local control
socket. The renderer receives a private URL, the file type and any CUE
frame interval. A seek reads a different byte range from the same URL.

The conversion setting controls sample processing. Disabled still permits
SMB passthrough. Automatic converts only when required by the renderer,
the output or a compatible conversion already in progress. My Library
retains its content endpoint for a missing service or a refused reservation.
A source that supplies only an SMB URL needs the service. Core gives an
optional module lookup 150 ms to find a share, then uses the module’s
content endpoint. Stop cancels pending delivery and clears prefetch state.

### What the listener sees

Suppose two compatible DSF tracks play through one PCM, FLAC or Vorbis response.
The transcoder can start reading B while A is still audible. It tells Core
the exact frame where B starts. Core keeps A on screen until the renderer
reports playback reaching that frame. Then Core changes the track, artwork
and elapsed time. The renderer keeps playing the same response.

A seek to 12 seconds into B keeps B selected. Core shows 12 seconds, retires
the old response and requests a new one at B’s target frame. The transcoder
reconstructs the conversion history and the renderer discards any extra
warm-up frames needed by its room filter. Each occurrence carries its
decoder’s own last seekable offset, independently of the displayed duration.
A missing limit leaves the active reader playing.

Direct playback seeks locally. If a converted B was prefetched behind
direct A, Core removes the old B before seeking A and queues a fresh B at
frame zero. A browser receiving just a local seek keeps its prepared reader
and moves the scheduled buffers back to the front of the queue.

## Timing model

Core owns queue order and logical play IDs. A processing session has one active
generation. A cut replaces the generation and its unguessable HTTP reader token.
A natural join replaces neither. Each reader starts at byte zero. The control
connection owns the generation and cancellation wakes a producer waiting for
input or a reader. Independent analysis jobs have no successor.

The producer keeps conversion state after decoding each source. Core offers
one successor or declares the end before the producer drains. A boundary
assigns the next occurrence a half-open interval beginning at the cumulative
output frame count. A partial DSD decimation period belongs to the next item.
The transport carries interleaved frames and the renderer reports the next
frame due, relative to this reader. Core adds the reader origin once and
advances the logical item only at an audible crossing. Capture clocks, live
edge selection and drift correction are restricted to live sources.

The public controls remain in milliseconds. On replacement Core holds the
target under the same logical ID until valid feedback from the new token.
The converter aligns a seek to a rational phase period before the target,
decodes filter history, discards actual output and drains only at the true end.

## Control, identity and ownership

Core checks the local WebSocket greeting for protocol 2. A mismatch leaves
direct routes available and reports that the matching bundle is needed.
Renderer capability `music_pcm` level 1 enables continuous PCM and FLAC.
Level 2 adds Ogg Vorbis. A level 1 renderer still receives Vorbis per track.
Level 0 receives individual files in supported containers. The public REST and queue WebSocket
contracts keep their existing units and play IDs.

The session ID lives across seeks. Each occurrence gets its own logical ID
even for repeated tracks. A generation has a renderer token and a separate
random reader path. Only the producer has share credentials. The stream URL
is a bearer capability and stays out of public playback state.

1. `Open` reserves a decoder. `Accepted` permits the reader to connect.
   `Opened` describes the initial track, output and signal path. Core asks
   for the next playable source immediately. The HTTP connection can already
   be waiting. A second playback GET returns 409 and a retired path returns 404.
2. Core supplies `Successor(after, revision, occurrence, source)` or a decision
   to end. The decoder may prefetch one source. The producer accepts only
   increasing revisions for the correct occurrence. Taking that decision at
   input EOF commits the join before the filter consumes the next source.
3. The producer reports a `Boundary` before output from the new source.
   The boundary carries that source’s optional seek limit. Core holds production at
   16 future crossings once it has 640 ms of audio. Very short tracks can
   extend this window to 256 crossings to avoid stalling initial buffering.
   At the limit Core ends the generation and resumes with the next selection.
   User pause, a full window and an edit awaiting resolution hold the producer
   independently. Core revises pending offers on audible and prepared runs.
   A committed edit replaces the audible run at current progress or a queued
   run from its start. A finish arriving first waits up to two seconds for
   the boundary channel.
4. A seek reuses the resolved source, closes the old reader and sends
   `SetSource` for the replacement. This avoids the ordinary resolution,
   fallback wait and error retry path. A paused seek waits for resume.
   Feedback from retired tokens cannot replace the visible target.
5. A missing successor decision times out after 20 seconds of active waiting.
   Core allows 15 seconds to resolve a successor. An incompatible or failed
   input ends the current run with a boundary diagnostic and leaves the next
   selection to ordinary queue policy. A stalled source has a 20 second
   progress deadline. A blocked response write has a 60 second deadline.
   A broken transfer lacks its final HTTP chunk. Unread routes expire after
   30 seconds. Closing the control connection cancels its outstanding work.

Each prepared decoder, active decoder and independent job consumes a slot.
The default is eight. Automatic routing keeps compatible PCM or FLAC
successors in the current server run when they could also play locally.
A playback request can reclaim a speculative slot. Preparing and retiring
speculative decoders runs off the control thread. With no spare slot the
join opens the next decoder after releasing the previous one.
The service returns busy immediately when all slots are occupied. Core retries
playback and SMB relay requests asynchronously for up to 250 ms while
cancelled graphs retire. Control messages, including Close, continue to flow.
Independent analysis jobs receive the first refusal. CLAP retains its own range,
mono conversion, optional approximate start, cancellation and lifetime.

## Frames and wire format

All fields are little endian. `application/vnd.kalinka.music-pcm` uses a
32-byte header. Its fields in order are eight bytes of magic `KALPCM2\0`,
u32 Hz, u16 channels, u16 sample code, u64 epoch and u64 absolute origin.
The epoch must match the URL. Codes 1 through 5 denote signed 16-bit,
packed 24-bit, 24-bit in 32 bits, signed 32-bit and float32. There are one
or two interleaved channels. A record begins with u64 absolute first frame,
u32 count and u32 payload bytes. Each record carries at most 4,096 frames.
The next first frame must equal the preceding exclusive end. Only a zero
count and zero bytes at the next frame followed by EOF ends the response.
Length is open until then. A single FLAC stream uses the same control
timeline with an unspecified STREAMINFO sample count. Vorbis uses the same
frame timeline. Its encoder takes blocks of 1,024 frames and a final partial
block. A track change never flushes the encoder. Ogg pages are emitted after
about 40 ms of encoded audio even if silence would take much longer to fill
a page. All three transports carry `X-Kalinka-Music`.

In source coordinates one DSD frame contains one byte per channel. Divide the
cumulative input count by the decimation ratio, flooring once, then map that
endpoint to the nearest PCM output frame using the fixed resampler’s tie
convention. For a seek, add the track's output origin to
`floor(ms × output_rate / 1000)` or an internal `output_frame` offset.
The presentation cursor and boundary frames are relative to that sum. A track at
reader frame B owns [B, next B). Core subtracts B before converting to
milliseconds. Only the first item starts partway through its track.

The decoder seeks to a reduced-ratio phase boundary before the required
input window. The VHQ window uses 8,192 input frames times the ceiling of
the downsampling ratio, plus twice the DSD processor's history when present.
This is a conservative allowance checked by suffix comparisons at the rates
below. It is not a proof for every ratio or libsoxr build. Missing history
or an inexact decoder landing fails explicitly. Opening a track independently
starts a fresh phase. The converter discards actual priming output and drains
once. Dither is indexed by the absolute output sample. Integer widening uses
the graph’s integer conversion directly.

The transcoder reports the required input history in frames, including the
phase alignment margin and any renderer filter lead-in. Core retains enough
predecessors to cover that interval, up to 256 descriptors and 48 KiB of
descriptor data within the 64 KiB control limit. If those limits leave a
hole at the requested position, Core keeps the current reader playing.
A seek farther into the track can still have enough history.

For an active room filter the native renderer advertises the preceding PCM
frames it needs at each standard output rate. Core forwards that map from the
start of a native run with DSP allowed. This informs the history budget even
when the initial prefix is zero. After resolving the rate the transcoder can
prepend the available frames to the stereo response.
`X-Kalinka-History-Frames` gives the actual prefix, bounded by available
history. The first wire frame and dither use the earlier origin. The DSP stage
feeds the prefix through the filter and discards it even if the profile is
bypassed during the cut. Duration, boundaries and feedback exclude the prefix.
The measured FIR suffix matched the uninterrupted result to 1e-12. PCM and
FLAC transport tests matched all bytes with 4,711 frames of history at 48 kHz.
Vorbis carried the same prefix length. A seek starts a new lossy encode,
so its decoded samples can differ from the uninterrupted stream.

The native reader bypasses the live servo, reserves 40 ms of music and
buffers up to half a second of decoded framed PCM. Its periodic report uses
frames written less the ALSA queue. The Web Audio backend schedules from a
common origin and cumulative frames, holds at most eight blocks per source
and accounts for output latency when available. Observation timestamps are
monotonic on each renderer. No clock synchronisation between hosts is needed.

## Software checks and measurements

The split after 20,001 of 176,400 DSD64 bytes per channel crossed at output
frame 10,000 and ended at 88,200. Both channels matched the uninterrupted
reference byte for byte on the native HTTP graph. Chromium compared every
decoded sample and rendered the responses through OfflineAudioContext.
The rendered PCM also matched every frame. At 48 kHz the Vorbis run crossed
at frame 2,721, ended at 24,000 and matched one uninterrupted Vorbis encode
of the same album on both channels. The worker received
those responses from the running service over loopback with Samba in Podman.
A concurrent independent 100 ms mono fragment produced 4,800 frames at 48 kHz.
The three-slot browser run peaked at 49,420 KiB RSS and used 0.098 CPU seconds
for the daemon, including the reference conversions. This exercises the audio
extraction used by CLAP. No embedding model was loaded.

The lossless suffix tests had zero frame displacement and zero differing
output samples, including DSD64 and DSD128 at aligned and unaligned joins,
176.4 and 48 kHz output, 44.1 ↔ 48 kHz, 192 → 44.1 and 48 kHz, and a
1,001 ms seek into a CUE range. Shifting the join comparison by a frame
failed the equality check as intended. The live VR probe produced 47,760 of
48,000 frames, reported 100 pending and yielded another 240 on explicit
drain. Music delivered all 48,000 without applying a delay constant.

A simulated trace crossed from A to B at 10,000, then sought in B. Core
published B buffering at 90,000 ms. The old finish and invalid zero left
that position unchanged. Relative frames 0 and 44,100 at 176.4 kHz produced
90,000 and 90,250 ms under the same B play ID. The compiled browser test
checked queue events and REST after each seek and continued into track two.

### Compiled browser

Headless Chromium ran the original player at `0355371a` with browser at
`ff5b9072`, the first implementation of the redesign, then the fixes. Core
forced conversion of local 44.1 kHz FLAC. The client alternated between
37 and 12 seconds. The table gives p50 / p95 milliseconds for 30 warm seeks
each way, excluding the first pair. The original published an interim zero
on all 63 commands including the final seek to 58 s. Both revisions eliminated
that flash. The first implementation regressed time to PLAYING.

| Direction | Original target visible | Fixed target visible | Original PLAYING | Reviewed PLAYING | Fixed PLAYING |
| --- | --- | --- | --- | --- | --- |
| Forward | 14.50 / 29.39 | 2.20 / 3.29 | 61.53 / 82.59 | 93.31 / 105.49 | 36.98 / 53.74 |
| Backward | 14.59 / 18.98 | 2.31 / 3.51 | 50.91 / 69.20 | 94.93 / 105.72 | 36.44 / 54.93 |

A separate opt-in probe connected the actual Web Audio sources to an
AudioWorklet recording sink. It compared the first decoded sample delivered
to the page with the expected marker and detected the first matching frame
in the rendered audio. The following times start at the queue command.
Visible is the target on the queue WebSocket. Decoded is arrival of the
worker block. Presented uses the render frame relative to the audio clock
at the command. Gap measures silence from the old audio cutoff to the new
marker on that clock. Observed is the page receiving the marker notification.
Audio clock quantisation and event delivery can reorder these measurements.
They exclude physical device latency.

Each row gives the first presentation in that direction, then warm p50/p95
in ms. First means the first seek during playback, with no disk cache flush.
PCM uses 44.1 kHz unless resampled to 48. DSD64 converts to 176.4 kHz.
SMB used Samba on loopback. Rapid sent 90, 12 and 65 seconds together
and timed the final target, alternating with a single return to 12.

| Workload | First | Visible | Decoded | Presented | Gap | Observed |
| --- | --- | --- | --- | --- | --- | --- |
| Reviewed PCM → 37 s | 51.61 | 4.6/7.6 | 41.2/62.9 | 83.5/103.8 | 71.9/95.1 | 80.0/107.8 |
| Reviewed PCM → 12 s | 103.85 | 5.1/7.6 | 49.6/67.4 | 92.2/106.8 | 83.5/106.8 | 87.4/105.1 |
| Fixed PCM → 37 s | 59.55 | 2.0/4.7 | 18.3/26.6 | 36.3/47.9 | 27.6/39.2 | 39.1/51.6 |
| Fixed PCM → 12 s | 27.62 | 2.3/17.8 | 18.4/30.7 | 36.3/47.9 | 27.6/39.2 | 35.3/54.7 |
| PCM 48 → 37 s | 16 | 2.3/5.3 | 17.1/24.9 | 37.3/37.4 | 32.0/37.4 | 41.0/50.0 |
| PCM 48 → 12 s | 48.02 | 2.2/3.6 | 19.5/33.0 | 37.3/48.0 | 26.7/37.3 | 45.1/61.8 |
| DSD64 → 37 s | 16 | 2.7/16.3 | 17.3/34.2 | 30.1/58.8 | 16.0/58.8 | 48.1/63.9 |
| DSD64 → 12 s | 47.93 | 3.1/6.5 | 21.6/32.6 | 47.9/58.8 | 16.0/58.8 | 47.5/70.9 |
| SMB PCM → 37 s | 56.64 | 2.3/4.3 | 17.3/24.3 | 36.3/47.9 | 27.6/39.2 | 34.6/54.0 |
| SMB PCM → 12 s | 36.33 | 2.0/5.8 | 17.6/30.5 | 30.5/47.9 | 27.6/39.2 | 34.3/52.3 |
| SMB PCM 48 → 37 s | 37.33 | 2.4/5.5 | 18.5/33.2 | 37.3/48.0 | 32.0/37.3 | 46.5/52.2 |
| SMB PCM 48 → 12 s | 26.67 | 2.1/19.2 | 17.4/22.5 | 32.0/37.4 | 26.7/37.4 | 34.5/51.5 |
| SMB DSD64 → 37 s | 58.82 | 2.4/16.6 | 20.3/32.2 | 47.9/58.8 | 39.9/58.8 | 49.9/68.7 |
| SMB DSD64 → 12 s | 16 | 2.4/4.1 | 18.8/25.1 | 16.0/58.8 | 16.0/58.8 | 49.1/64.0 |
| FLAC transport → 37 s | 68.25 | 2.3/4.4 | 32.4/55.6 | 47.9/68.2 | 47.9/47.9 | 49.9/70.6 |
| FLAC transport → 12 s | 56.64 | 2.0/16.6 | 32.6/54.1 | 47.9/71.2 | 47.9/59.5 | 49.4/82.1 |
| Rapid → 65 s | 27.62 | 4.7/34.0 | 19.0/37.3 | 32.0/47.9 | 26.2/39.2 | 36.7/64.5 |
| Rapid → 12 s | 27.62 | 2.2/4.5 | 17.5/25.6 | 36.3/39.2 | 27.6/39.2 | 34.9/48.9 |

The original browser rebuilt its audio clock on each seek. Its marker
notifications arrived in 96.2/183.6 ms forward and 89.6/151.5 ms backward.
Only the wall time to notification is comparable across those clocks.
In the eight fixed workloads all 496 sequences produced the correct marker
with no zero positions or detected underruns. Each observation continued
for 35 ms after the marker and PLAYING, or 500 ms for the last four per run.
The local PCM run used 3.24 daemon CPU seconds and peaked at 29,076 KiB RSS.
SMB DSD64 used 4.93 seconds and 35,108 KiB.

The original redesign recreated a worker and repeated output-rate discovery
on every cut. The fix cancels the fetch, reuses the worker and compatible
clock, rejects stale epochs and schedules the first block 16 ms ahead.
An 8 ms lead with one message per PCM record sometimes ran dry at high
rates. The worker now batches validated records into about 125 ms of audio
and starts scheduling with the first block. Neither the 1,000 ms live HTTP
reserve nor Core's fallback wait is on this path.

### Seek checks after the architecture review

These measurements use the compiled browser and the service on this host.
They time the first presented target sample on the Web Audio clock after
a warm seek. Each run alternated 37 s and 12 s and excluded the first pair.

| Transport | Warm seeks per build | Previous median / p95 | Revised median / p95 |
| --- | ---: | ---: | ---: |
| PCM | 120 | 36.3 / 50.8 ms | 36.3 / 47.9 ms |
| FLAC | 120 | 47.9 / 71.2 ms | 36.3 / 47.9 ms |
| Vorbis, interleaved comparison | 176 | 36.3 / 47.9 ms | 36.3 / 47.9 ms |

The initial 120-seek Vorbis check measured 39.2 / 50.8 ms after the change.
The follow-up rebuilt the previous browser, used saved Core and service
snapshots, and ran previous, revised, revised, previous. None of the runs
reported an incorrect sample, an underrun or a transition through silence.
The browser figures exclude DAC and amplifier latency.

### Seek timing with the shared switcher

The same Chromium marker probe ran on local 44.1 kHz FLAC before and after
sharing the switcher. The table combines forward and backward seeks and
shows command-to-presentation time in milliseconds. Each run excludes the
first pair. The baseline has 60 warm seeks per format. The new build has
120 per format across two runs.

| Transport | Prior p50 / p95 | Shared switcher p50 / p95 |
| --- | --- | --- |
| PCM | 36.3 / 79.9 | 36.3 / 50.8 |
| FLAC | 59.6 / 132.1 | 47.9 / 71.2 |
| Ogg Vorbis | Per track | 36.3 / 47.9 |

Every probe reached the requested marker without a zero position or detected
underrun. Scheduling varied between runs. The slowest warm PCM seek took
199 ms in the first run and 60 ms in the repeat. In three alternating runs
of the local service benchmark, the median time to the first HTTP block
changed by at most 0.06 ms across the six workloads below for local inputs.

### Service

`benchmarks/continuous_seek.py` times the local Open command through the
first 4,140 HTTP body bytes. The inputs are 100 seconds long. The first pair
is excluded, leaving 30 samples per direction. Each entry below is p50 / p95
in ms. The WAV columns compare identical transports. The last two columns
measure the fixed playback path and median Linux process read counts in KiB
after a further read equivalent to 40 ms of PCM.
These counts include read-ahead, control and socket reads.

| Input and output | Direction | Original WAV | New WAV | Framed PCM | Read KiB |
| --- | --- | --- | --- | --- | --- |
| Local FLAC 44.1 | forward | 1.47 / 1.9 | 1.47 / 2.1 | 1.39 / 1.9 | 352 |
| Local FLAC 44.1 | backward | 1.45 / 2.12 | 1.46 / 2.2 | 1.36 / 1.96 | 352 |
| Local FLAC 44.1 → 48 | forward | 2.0 / 2.33 | 2.55 / 3.09 | 2.13 / 2.81 | 540 |
| Local FLAC 44.1 → 48 | backward | 2.07 / 2.42 | 2.53 / 3.0 | 2.1 / 2.68 | 548 |
| Local DSD64 → 176.4 | forward | 1.76 / 2.25 | 1.77 / 2.15 | 1.42 / 1.79 | 1720 |
| Local DSD64 → 176.4 | backward | 1.77 / 2.17 | 1.78 / 2.94 | 1.43 / 1.81 | 1708 |
| SMB FLAC 44.1 | forward | 6.05 / 6.58 | 5.77 / 6.7 | 5.54 / 6.4 | 1607 |
| SMB FLAC 44.1 | backward | 5.87 / 6.65 | 5.83 / 6.4 | 5.48 / 5.92 | 1607 |
| SMB FLAC 44.1 → 48 | forward | 6.55 / 7.42 | 6.52 / 7.23 | 5.98 / 6.99 | 1927 |
| SMB FLAC 44.1 → 48 | backward | 6.55 / 7.18 | 6.42 / 7.17 | 6.08 / 6.89 | 1927 |
| SMB DSD64 → 176.4 | forward | 6.21 / 7.26 | 5.87 / 6.61 | 5.44 / 5.98 | 2953 |
| SMB DSD64 → 176.4 | backward | 6.37 / 7.59 | 5.92 / 6.66 | 5.51 / 6.38 | 2953 |

The same DSD seek read roughly 1.7 MiB locally at both 12 and 90 seconds.
The service measurements include filter priming and the first encoder bytes.
They exclude source resolution, output reconfiguration and physical onset.
The first forward framed request took 4.98 ms locally and 21.16 ms over
loopback SMB for FLAC. Neither test reproduced a one-second service delay.
The default radio reserve and hardware fixups remain in place.

### Reproduction and limits

Use the development Python environment with both native targets built.
Pass the executable path to `python benchmarks/continuous_seek.py`, adding
`--music` for the single-reader path. For Samba set `FIXTURE_DIR` to an empty
directory exported by the test share and `AUDIO_ROOT` to its guest SMB URI.
Run `python benchmarks/continuous_album.py` for the control and byte checks.
The companion's `python3 test/gapless_smoke.py /path/to/KalinkaPlayer` uses
the same fixture generator. Set `KALINKA_BROWSER_BUILD` to the absolute
compiled web directory and `KALINKA_CACHED_BROWSER_BUILD` to an earlier
build for `make e2e-test ARGS="-s"`. Set `CHROME_EXECUTABLE` when needed.
Use the following command in the player checkout for the Linux marker run.

```sh
KALINKA_SEEK_REPEATS=31 KALINKA_SEEK_TRACE=/tmp/seek.json \
  python -m pytest -s tests/e2e/test_browser_playback.py -k processed
```

Add `KALINKA_SEEK_RATE=48000` for resampling or `KALINKA_SEEK_DSD=1` with
`KALINKA_SEEK_RATE=176400` for DSD. Add `KALINKA_SEEK_SMB=1` to use the
Podman Samba fixture. Use `KALINKA_SEEK_FORMAT=flac` or
`KALINKA_SEEK_FORMAT=vorbis` for compressed transport. Set
`KALINKA_SEEK_RAPID=1` for rapid commands.
Omit the trace variable to time queue events without the probe.
For original FLAC playback over SMB, set `KALINKA_SEEK_SMB=1` and run
`python -m pytest tests/e2e/test_browser_playback.py -k direct_smb`
with the compiled web directory set. This exercises Automatic and Disabled
with seeks in both directions and a transition to the next file.

The comparison covers compatible decoded formats. A change of input
format, a direct-source handover or an old renderer can require a fresh
source. No seamless rate switch is assumed. The producer takes the next
prepared StreamNodes decoder at EOF. An incompatible
decoded format closes the generation even when the output rate could stay
the same. An edit to already committed future audio can cause a conservative
rebuild even if the audible successor did not change. Native FIR history
depends on the advertised rates and available media. IIR state, crossover
transients and changes to active profiles are outside the FIR equality test.
The software checks establish equality after quantisation at tested settings.
They do not bound all floating paths, feedback jitter, hardware queue latency,
real-network SMB behaviour or a Raspberry Pi's throughput.

### Release notes

- Direct SMB playback serves the original file through the C++ transcoder.
  The renderer handles decoding, seeking and track transitions.
- Compatible server-converted tracks, including DSD from network shares,
  play through one continuous PCM, FLAC or Ogg Vorbis stream.
- Seeking keeps the current track and displays the requested position while
  the output buffers. The browser uses the same playback controls as before.
- Supported server installations include the local conversion service by
  default. Renderer-only hosts continue to use the renderer package alone.


## Verification checklist

The development runs used both generated schema sets. The renderer and audio
schemas in the browser checkout matched the canonical files byte for byte.

- `make proto`, `make renderer-build`, the explicit `kalinka-renderer-tests`
  target and `make transcoder-build` all completed. CTest ran with
  `--output-on-failure --no-tests=error`. The native suite passed 1,363 of
  1,364 across null and paced ALSA. One physical mixer check was skipped.
  The transcoder suite passed 107 plus ten SMB cases. The dedicated Samba
  script passed eleven tests in each of two configurations. It checked
  exact byte ranges, slot release and the native renderer’s decoded samples.
- `make test` passed 7,881 tests with nine skips. After adding SMB passthrough,
  656 targeted server tests passed, including playqueue and renderer tests.
  `make test-playqueue` passed 78. `make e2e-test` passed 20 with both
  compiled companions and the local service. The cached browser selected
  a supported format, sought successfully and played a direct track after
  the service stopped. The two direct SMB cases skipped on a local library
  both passed against Samba. The browser also played server-converted DSD
  from the share at 176.4 kHz.
- `python -m pytest -q scripts/tests/test_install_release.py` passed 42 cases
  and 42 subtests. The image build-library and renderer-image scripts passed
  with the root-only ownership check skipped. CMake staging and two service
  starts confirmed a 0700 socket directory, 0600 socket and startup version.
  The installer tests simulate a fresh install and an upgrade from 5.27.0
  without the transcoder to a fixture bundle with the service available.
  A distribution upgrade and image boot still need validation on a supported
  target.
- In the companion, `flutter pub get`, `scripts/gen_renderer_proto.sh`,
  `dart analyze lib/renderer`, `flutter build web`, 53 renderer client tests,
  nine Chrome backend tests, 14 smoke fixtures and two web packaging tests
  passed. Both checkouts passed `git diff --check`.
