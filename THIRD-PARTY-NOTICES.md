# Third-party notices

Kalinka is licensed GPL-3.0-or-later (see [LICENSE](LICENSE)). It bundles, links against, or downloads at runtime the components below, each under its own terms. This list covers third-party material; it is not a dependency manifest.

## Jamendo artwork

`packages/kalinka-plugin-jamendo/src/kalinka_plugin_jamendo/icons/jamendo.svg`
uses the unmodified icon paths from Jamendo's official white logo:
https://images.jamendo.com/jamendomusic/static/svg/jamendo-music-logo-white.svg
(retrieved 2026-10-30). The icon is presented separately from the wordmark.
Jamendo's artwork and trademarks remain its property and are not covered by
the GPL license for Kalinka's source code.

## Project branding

The Kalinka logo, icon and related artwork under `docs/images/` are **not** under the GPL that covers the source. They are licensed separately — see [LICENSE-ASSETS](LICENSE-ASSETS) — and require the author's permission to use or redistribute.

## Bundled source

| Component | Where | License |
|---|---|---|
| [minimp3](https://github.com/lieff/minimp3) | `packages/kalinka-renderer/src/native_player/minimp3/` | CC0-1.0 (public domain dedication) |
| [mutagen](https://github.com/quodlibet/mutagen)'s `click.mpc` test file | `packages/kalinka-renderer/tests/data/click.mpc` | GPL-2.0-or-later |

minimp3 is vendored verbatim, with its upstream notice retained in the headers.

## Kalinka Supervisor

The supervisor binary includes the Go runtime and standard library, `golang.org/x/sys` (BSD-3-Clause), and `github.com/godbus/dbus/v5` (BSD-2-Clause). Its Debian package installs the [copyright and license notices](packages/kalinka-supervisor/debian/copyright) in `/usr/share/doc/kalinka-supervisor/copyright`.

## PFFFT

The native renderer builds the partitioned FIR filter with PFFFT v1.3.0. The renderer packages include its FFTPACK licence. [PFFFT](https://github.com/marton78/pffft), [licence text](packages/kalinka-renderer/third_party/PFFFT-LICENSE.txt).

## libsmb2

The transcoder reads network shares with libsmb2 7.0.0, which it downloads when it is built and links statically. [libsmb2](https://github.com/sahlberg/libsmb2), LGPL-2.1-or-later. Its packages carry the licence under `/usr/share/doc/kalinka-transcoder/`.

## Linked by the renderer (C++)

The transcoder links them too, except ALSA. These are system libraries resolved at build time; the Debian and RPM packages depend on the distribution's own builds rather than shipping copies. The Flatpak takes FLAC, Vorbis, libxml2, ALSA, libcurl, OpenSSL and Highway from its Freedesktop runtime and ships its own builds of the rest, with their licences under `/app/share/licenses/`.

| Component | License |
|---|---|
| [FLAC / libFLAC++](https://xiph.org/flac/) | BSD-3-Clause |
| [FAAD2](https://github.com/knik0/faad2) (AAC decoding) | GPL-2.0-or-later |
| [libmpcdec](https://www.musepack.net/) (Musepack decoding) | BSD-3-Clause |
| [libxml2](https://gitlab.gnome.org/GNOME/libxml2) (DASH manifests) | MIT |
| [ALSA (libasound)](https://www.alsa-project.org/) | LGPL-2.1-or-later |
| [libcurl](https://curl.se/) | curl license (MIT-style) |
| [OpenSSL 3 libcrypto](https://openssl-library.org/) (profile SHA-256) | Apache-2.0 |
| [Protocol Buffers](https://protobuf.dev/) | BSD-3-Clause |
| [Boost](https://www.boost.org/) | BSL-1.0 |
| [spdlog](https://github.com/gabime/spdlog), with its bundled [fmt](https://github.com/fmtlib/fmt) | MIT |
| [curlpp](https://github.com/jpbarrette/curlpp) | MIT |
| [soxr](https://sourceforge.net/projects/soxr/) | LGPL-2.1-or-later |
| [Highway](https://github.com/google/highway) | Apache-2.0 |
| [Vorbis / libvorbisfile](https://xiph.org/vorbis/) | BSD-3-Clause |
| [GoogleTest](https://github.com/google/googletest) (tests only) | BSD-3-Clause |

## Python dependencies

Installed from PyPI at build or install time, not redistributed in source form. Principal ones: FastAPI, Starlette, Uvicorn and Pydantic (MIT); zeroconf, ssdpy, ifaddr, aiosqlite, musicbrainzngs and watchfiles (LGPL/MIT/BSD per project); Mutagen (GPL-2.0-or-later); Pillow (MIT-CMU); httpx, requests, PyYAML, schedule, rapidfuzz and sqlite-vec (MIT/Apache-2.0/BSD per project). Each package carries its own license metadata in the installed environment.

## Downloaded at runtime

Not shipped with the packages. Fetched on first use when the corresponding feature is enabled, and subject to the terms of their publishers.

| Component | Used for | Notes |
|---|---|---|
| [LAION CLAP](https://github.com/LAION-AI/CLAP) (ONNX conversions) | Smart Search over local audio | Model weights carry their own terms; see the upstream project |
| Sentence-Transformers MiniLM (ONNX conversion) | Shared text embedder | Apache-2.0 upstream |
| [MusicBrainz](https://musicbrainz.org/) database, reduced to artists, releases, tracklists and genres | My Library's matching | [CC BY-NC-SA 3.0](https://creativecommons.org/licenses/by-nc-sa/3.0/), non-commercial use, for its genres and cover art data. The rest is core data, CC0 1.0 |
| Jamendo caption index | Smart Search over the Jamendo catalog | Derived from the Jamendo API under its terms of use |

## Services

The optional [TIDAL plugin](https://github.com/Kalinka-Player/kalinka-plugin-tidal) uses
[tidalapi](https://github.com/EbbLabs/python-tidal) (LGPL-3.0-or-later), installed
from PyPI, to access TIDAL with the user's account.

My Library's enricher talks to [AcoustID](https://acoustid.org/), [MusicBrainz](https://musicbrainz.org/), Wikidata and Deezer; the Jamendo plugin talks to the [Jamendo API](https://developer.jamendo.com/). Each requires you to supply your own API key where one is needed, and use is subject to those services' terms rather than this project's license.

## Appliance images

The `kalinka-image-v*` releases are Debian 13 systems with Kalinka installed. Everything outside this repository in those images is packaged software under its own license; `/usr/share/doc/<package>/copyright` inside a running image is authoritative.

The Raspberry Pi images carry the Raspberry Pi kernel (GPL-2.0, source at [raspberrypi/linux](https://github.com/raspberrypi/linux) and in `archive.raspberrypi.com`) and the Raspberry Pi firmware, under the Broadcom redistribution licence in `/boot/firmware/LICENCE.broadcom`. The rest comes from Debian, as on the x86-64 image.
