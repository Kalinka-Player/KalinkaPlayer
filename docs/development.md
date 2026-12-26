# Development

How to build the Debian packages and run the server from a source checkout.

## Debian Package
Deb packages are provided in the [Releases](https://github.com/Kalinka-Player/KalinkaPlayer/releases) section. The whole app bundle (server, plugins, SDK) is pure Python and arch-independent (`_all.deb`); only the renderer and the transcoder ship per-arch builds, from their own `kalinka-renderer-v*` and `kalinka-transcoder-v*` releases.

### Building Debian packages
The build produces **separate** `.deb` packages — one for the server, one per plugin, and one each for the renderer and the transcoder — and collects them in the top-level `debs/` directory. The server and plugin packages are `Architecture: all` and install on any machine.

#### Prerequisites
Install the required system dependencies:
```bash
sudo apt install python3 python3-venv python3-pip make git dpkg-dev
```
Python 3.11+ is required (production runs 3.13). The server packages are pure Python; only the renderer and the transcoder need a C++ toolchain (`make renderer-deb`, `make transcoder-deb`; step 1 of [Running from source](#running-from-source-development) lists the packages it builds with).

#### Build process
Clone the repository and build — there's no virtualenv to set up by hand, the build provisions its own:
```bash
git clone https://github.com/Kalinka-Player/KalinkaPlayer.git
cd KalinkaPlayer
make build-all-deb
```
On first run `make build-all-deb` creates a `.venv` with the wheel-build toolchain (or reuses an already-active `$VIRTUAL_ENV`), builds the server and every plugin, and moves the artifacts into `debs/`. To build against a specific interpreter, pass it explicitly: `make build-all-deb PYTHON=/path/to/python3.13`.

You can also build pieces individually: `make kalinka-server-deb`, `make kalinka-plugins-deb`, `make renderer-deb` or `make transcoder-deb`; `make build-env` just provisions the venv without building anything. Run `make help` to list all targets.

The app bundle — the server and the first-party plugins — shares one version, derived from a single `kalinka-vX.Y.Z` git tag via setuptools-scm (one tag per release). The plugin SDK is versioned independently by its own SemVer; plugins pin its major version (currently `>=3,<4`), so backwards-compatible minor/patch SDK bumps don't break them — only a major bump is breaking. See [RELEASING.md](../RELEASING.md) for the full release and version-bump procedure.

#### Cleaning build artifacts
```bash
make clean
```
This removes compiled objects, shared libraries and Python build artifacts.

#### Installation
Install the server first, then the plugins you want:
```bash
sudo dpkg -i debs/kalinka-server_*.deb
sudo dpkg -i debs/kalinka-plugin-*.deb
sudo apt install -f   # install any missing dependencies
```
The renderer is not part of that bundle — build and install it separately (`make renderer-deb`, then `sudo apt install ./packages/kalinka-renderer/kalinka-renderer-*.deb`), or take a published one with `./scripts/install-renderer.sh`, if this machine should play audio itself. The server runs as the `kalusr` system user and the renderer as `kalrndr`, the only one of the two in the `audio` group.

At startup `kalinka.service` runs `/opt/kalinka/bootstrap.sh`, which creates `/opt/kalinka/venv` and pip-installs every wheel found under `/opt/kalinka/wheels/`. Plugins ship their wheel there and trigger a server restart, so they're picked up automatically (see [`docs/plugin-deb-packaging.md`](plugin-deb-packaging.md)).

#### Service management
- Restart: `sudo systemctl restart kalinka.service`
- Check status: `systemctl status kalinka.service`
- View logs: `journalctl -u kalinka.service`

# Running from source (development)

`make dev-setup` + `make dev-run` get you a running server from a source checkout — no root, no systemd, and nothing written to the system's `/etc` or `/var`. Everything lives in a per-user "fakeroot" under `$KALINKA_PREFIX` (default `~/kalinka`), and the editable installs mean Python edits are picked up on the next restart.

The dev venv needs **Python 3.11+** (production runs 3.13). `make dev-setup` creates the venv with `python3` and refuses to proceed against anything older than 3.11.

1. Clone the repo and install the system prerequisites (including Python 3.11+):
```bash
git clone https://github.com/Kalinka-Player/KalinkaPlayer.git
cd KalinkaPlayer
sudo apt install python3 python3-venv
```
   To use a specific interpreter, pass it explicitly: `make dev-setup PYTHON=/path/to/python3.13`.
   To also build and run the renderer locally (audio playback), see `make renderer-build` — that one needs the C++ toolchain (`g++ cmake pkg-config protobuf-compiler libprotobuf-dev libboost-dev libcurlpp-dev libssl-dev libcurl4-openssl-dev libflac++-dev libvorbis-dev libxml2-dev libfaad-dev libmpcdec-dev libsoxr-dev libhwy-dev libasound2-dev libspdlog-dev libfmt-dev`), and with GoogleTest installed (`libgtest-dev libgmock-dev`) it builds the renderer's tests too, which `ctest --test-dir packages/kalinka-renderer/build` runs.
2. One-step setup. Creates a virtualenv at `.venv` with `python3` (or **reuses an already-active `$VIRTUAL_ENV`** — it never makes a second venv), installs the SDK, server and all bundled plugins editable, then pytest, flake8 and the other tools in `requirements-dev.txt`, and seeds the fakeroot directory tree. It writes no config: the server starts on its defaults and keeps only the settings you change:
```bash
make dev-setup
```
3. Run the server in the foreground (Ctrl-C to stop):
```bash
make dev-run
```
   It prints where everything lives and tees output to a log file, so you have logs to grep instead of only stdout:
   - config:        `~/kalinka/etc/kalinka/kalinka_conf.cfg`
   - state & DB:     `~/kalinka/var/lib/kalinka/`
   - logs:          `~/kalinka/var/log/kalinka/server.log`
   - music drop-off: `~/kalinka/srv/kalinka/music`

   Forward server flags with `ARGS` (e.g. `make dev-run ARGS=--debug`), and relocate the whole tree with `make dev-run KALINKA_PREFIX=/path/to/root`.

   Logs here carry the full `date time LEVEL thread name: message` format. Under systemd both the server and the renderer switch to the terser format journald expects — no timestamp or level of their own, since journald records those itself — and `KALINKA_LOG_FORMAT=journal make dev-run` shows you that format from a source checkout (`full` forces the other direction). It is not auto-detected here because `dev-run` pipes output through `tee`.
4. **Restart to pick up changes.** Python edits go live on restart — either click **Restart** in the app (this works without systemd: `dev-run` watches the restart trigger in the fakeroot and relaunches) or Ctrl-C and re-run `make dev-run`. After editing renderer C++, rebuild with `make renderer-build` (or `make renderer-bin`, which skips the tests) and restart the renderer binary.
   Enabling an optional feature (Smart Search) in **Settings** queues its optional packages, and the next start installs them into the venv before the server comes up, whether **Restart** in the app or Ctrl-C and `make dev-run` again — the same flow `kalinka.service` runs at boot in production.
5. Open the Kalinka app: the server appears in its list under the name you configured. Pick it and tap **Connect**, or use **Enter Address Manually** with `<host>:8000`.

## Python runtime dependencies

Each package declares compatible versions in `pyproject.toml`. Plugins declare
on-demand packages in `optional_packages.py`. Keep shared requirements consistent
and cap each range below the first untested major version.

The release pins direct and indirect dependencies in
[constraints.txt](../constraints.txt). The server ships that file at
`/opt/kalinka/constraints.txt`. Both bootstrap and later pip installs use it.
For example, enabling Smart Search months
after installing an image still gets the tokenizer tested with that release.
On upgrade, bootstrap also checks installed versions against the pins. It
corrects mismatches and leaves unused optional packages uninstalled.
The plugin installer checks the wheel before it applies the Debian package.
It rejects dependencies that conflict with the constraints, or that would
replace a library with a version another installed package does not accept.
Replacing a library restarts the server.

To update a dependency, change the pin and any affected indirect pins together.
Change the module's range only if its compatibility changed. Run
`make dev-setup` to refresh the development environment and its copy of the
constraints, then run the checks from the repository root.

```bash
python -m pip check
python -m pytest packages/kalinka-server/tests/test_optional_package_wheels.py
make test
```

The wheel tests check all bundled modules on 64-bit ARM and x86-64.
The tests that resolve against PyPI need network access.

# Testing

```bash
make test
```
Runs the SDK, server and plugin test suites, each from its own package directory, and the retrieval benchmark's own tests. They run in the venv `make dev-setup` made, or the one that is active, so there is no need to activate it first; `make lint` and `make test-playqueue` do the same. Another environment that has the packages, a conda env say, works with `VENV=/path/to/env`. The server's play queue suite is slow and flaky, so it runs on its own with `make test-playqueue`. The renderer has its own C++ test set under `packages/kalinka-renderer/tests` (built when GoogleTest is installed). Every pull request runs the same targets in CI.

Every one of those suites loads `tests/support/network_guard.py` through its own pytest settings, so no unit test leaves the machine: a name lookup, connection or datagram beyond loopback is refused as it would be offline, and the test that made it fails naming each one, as does a test whose MusicBrainz call is left unstubbed. Stub the call instead. A test that has to reach the network on purpose, as the PyPI wheel check does, carries `pytest.mark.network`. A new suite needs the same `-p network_guard` and `pythonpath` settings as the others, a package in its `pyproject.toml`, anything else in a `pytest.ini`: `test_network_guard.py` in the server suite starts every suite `make test` runs and fails for one without them.

To check search deadlines on a Raspberry Pi, run this from the repository root in the development environment. Use a temporary directory with enough space for the synthetic library.

```bash
KALINKA_SYSTEM_TEST_LARGE_TRACKS=47000 python -m pytest -q -s \
  packages/kalinka-plugin-localfiles/tests/test_large_library_search.py
```

The test prints response times for a typed query, a decade search and a Home suggestion. It requests name matches and Smart Search results concurrently through the HTTP routes. It uses the real SQLite indexes and a fixed query vector so it can run offline. The timings exclude text encoding and network latency. The ordinary test suite uses 10,000 tracks.

```bash
make e2e-test
```
Starts a server from the checkout through `scripts/dev_run.sh` in a throwaway fakeroot and drives it as the app does, over its HTTP API and `/queue/ws`: it indexes an album the tests write, browses and searches it, queues it and plays it on a simulated renderer, restarts the server, and drops the renderer's link mid-track. It needs no sound card and no network, and takes seconds — see [tests/e2e/README.md](../tests/e2e/README.md).

The renderer's MP4 parsers read DASH segments and MP4 files straight from the network, so they also have libFuzzer targets, built with Clang under AddressSanitizer and UndefinedBehaviorSanitizer:

```bash
cd packages/kalinka-renderer
CC=clang CXX=clang++ cmake -S . -B build-fuzz -DKALINKA_BUILD_FUZZERS=ON
cmake --build build-fuzz --target FragmentedMp4Init_fuzz FragmentedMp4Segments_fuzz Mp4Movie_fuzz
mkdir -p build-fuzz/corpus && cp tests/data/dash/16/chunk-*.m4s build-fuzz/corpus/
build-fuzz/FragmentedMp4Segments_fuzz -max_total_time=600 build-fuzz/corpus
```
`FragmentedMp4Init_fuzz` takes the `init-stream0.m4s` fixtures as its seeds instead, and `Mp4Movie_fuzz`, which reads whole files' sample tables and fragment indexes, the `.m4a` and `.mp4` files under `tests/data/aac`. A crash leaves the failing input as a `crash-*` file; passing that file to the fuzzer replays it.

Four larger checks are opt-in because they are slow and need the outside world. `make system-test` runs the full-stack indexing test (a server of its own, a Samba share in podman, real enrichment and embedding) — see [tests/system/README.md](../tests/system/README.md). `make install-test` runs `scripts/install-release.sh` against the latest release on throwaway Debian 13 systems, plain and DietPi-like, checks that it refuses an Ubuntu 22.04 whose Python is too old, and that it installs on a Debian 12 without the Bluetooth plugin its BlueZ is too old for, in podman or docker — see [tests/install/README.md](../tests/install/README.md). `make release-test` upgrades a used streamer to this commit on a virtual machine, builds a new image from it and checks both before a release — see [tests/release/README.md](../tests/release/README.md). `make bench-sdd` measures what semantic search actually retrieves: it indexes the 706 recordings of the Song Describer Dataset through the shipped pipeline and scores the `/ai_search` endpoint against the 1106 human captions that came with them, reporting retrieval quality and a per-stage timing breakdown — see [benchmarks/sdd/RUNBOOK.md](../benchmarks/sdd/RUNBOOK.md). That directory also holds `device_probe.py`, a single file to copy onto a Raspberry Pi (or any target) to find out what one track costs it to embed and where those seconds go; the reference measurement is [benchmarks/sdd/results_device.md](../benchmarks/sdd/results_device.md).

