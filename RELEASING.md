# Releasing & Versioning

How to cut a release and bump versions in this monorepo. Read this before
tagging or changing any version — it is the source of truth for the process.

## The model (five version lines)

There are five independent things to version, and they work differently:

| What | Packages | Versioned by | Needs a git tag? |
|------|----------|--------------|------------------|
| **App bundle** | `kalinka-server`, `kalinka-plugin-localfiles`, `kalinka-plugin-musiccast`, `kalinka-plugin-dummydevice`, `kalinka-plugin-jamendo`, `kalinka-plugin-upnp`, `kalinka-plugin-bluetooth` | A single `kalinka-vX.Y.Z` git tag (via setuptools_scm) | **Yes** |
| **Renderer** | `kalinka-renderer` (deb/rpm/flatpak) | Its own `kalinka-renderer-vX.Y.Z` git tag | **Yes** (its own) |
| **Transcoder** | `kalinka-transcoder` (deb/rpm) | Its own `kalinka-transcoder-vX.Y.Z` git tag | **Yes** (its own) |
| **Plugin SDK** | `kalinka-plugin-sdk` | Its **own SemVer** — a constant in source | **No** |
| **Appliance images** | `kalinka-*-rpi234-arm64.img.xz`, `kalinka-*-rpi5-arm64.img.xz`, `kalinka-*-rpi234-display-arm64.img.xz`, `kalinka-*-rpi5-display-arm64.img.xz`, `kalinka-*-amd64.img.xz`, `kalinka-*-rpi1-renderer-armhf.img.xz` | Their own `kalinka-image-vX.Y.Z` git tag | **Yes** (its own) |

- The **app bundle** is lockstep: one tag versions the server and all
  first-party plugins together.
- The **renderer** has its own release train: a `kalinka-renderer-v*` tag
  builds only the renderer packages, and an app-bundle release never rebuilds
  or re-ships the renderer. Devices upgrade the renderer only when its own
  version moves — a server patch release doesn't restart renderers mid-playback.
- The **transcoder** has its own train for the same reason: it is a compiled
  program with a package per distribution. It is built from the renderer's
  audio code, so a fix there may need a release of both.
- The **appliance images** have their own train too, and for the same reason twice over: they change when Debian or Raspberry Pi's packages do or when the first-boot machinery does, none of which is an app release, and they are over a gigabyte of assets that has no business riding along with every patch. Which app-bundle release goes inside them is a separate choice made at build time.
- The **SDK** is the plugin API contract, versioned by its **own SemVer**,
  independent of the app/`kalinka-v*` version. **Major** = a breaking API
  change; **minor** = a backwards-compatible addition; **patch** = a fix.
  Plugins and the server pin it within the current major, as
  `kalinka-plugin-sdk>=3,<4` (some with a minor floor, such as the server's
  `>=3.30,<4`), so backwards-compatible minor/patch bumps (`3.20 → 3.21 → …`)
  never break existing plugins, while a major bump (`→ 4.0`) does — those
  plugins must be re-pinned and rebuilt. The SDK's `3.x` measures **API
  compatibility**; the app's own `kalinka-v*` version measures **product
  maturity** — they are different axes and are expected to differ. The
  server also verifies the installed SDK version at startup and
  refuses to run on a mismatch (see [Runtime enforcement](#runtime-enforcement-startup-guard)).

Old per-package tags (`kalinka-server-v*`, `kalinka-plugin-*-v*`, `release-*`)
are inert — nothing matches them anymore. Leave them or delete them; they have
no effect.

---

## When to release

SemVer picks the digit, the calendar picks the date. Keep those two decisions apart: a week that produced one feature is still a MINOR even if it merged the day after a release, and a week of nothing but fixes is still a PATCH even when the window comes round. The moment the calendar starts choosing the number, the number stops meaning anything.

| Line | How often |
|------|-----------|
| **App bundle** (`kalinka-v*`) | At most weekly. Finished work waits for the window. |
| **Renderer** (`kalinka-renderer-v*`) | Only when renderer code changes — no schedule. |
| **Transcoder** (`kalinka-transcoder-v*`) | Only when its code, or the renderer code it is built from, changes in a way it needs — no schedule. |
| **SDK** | Once per app release: the first API change after a release bumps it, and the API changes that follow before that release ships ride on the same number. |

- **App bundle — a weekly ceiling, not a weekly quota.** Every release is an `install-release.sh` run for every user, so four releases in a week is four interruptions carrying value they would have taken in one. Nothing says you must ship each week; the rule only caps how often. Between windows `main` accumulates unreleased work, which is fine as long as `main` stays releasable — that is the standing cost of holding the line.
- **A defect that is hurting users in the field ships immediately**, as a PATCH, window or no window. Having that escape hatch is exactly what makes the weekly ceiling comfortable to hold for everything else.
- **The renderer is deliberately rarer.** Upgrading it restarts playback on the device, so it moves only when its own code changes and never merely to keep pace with a server release. When a change spans both, release the renderer first so no renderer is left talking to a server it cannot understand.
- **The SDK moves once per release.** The first API change after a release bumps it in the same commit, so the bump is never forgotten; the API changes that follow before the next release extend that version rather than bumping again. `make build-all-deb` publishes `kalinka-plugin-sdk_<version>_all.deb` only on an app release, so a number that never shipped is a difference no plugin author can pin, while two different *shipped* APIs under one number is the thing the number must never allow — an API change after a release always bumps. The REST API version moves the same way.

---

## Try a candidate

Build a branch's packages, and images with them inside, without offering them to anyone. Don't use a pre-release or a tag for this: servers read the releases feed, which lists both, and would offer it.

```bash
gh workflow run image-build.yml --ref my-branch -f candidate=true -f rpi234=false -f rpi5=true -f amd64=true
gh run list --workflow image-build.yml --limit 1    # the run's id
gh run watch <id>
gh run download <id> -n image-rpi5                  # or debs-all, the packages alone
```

Or run **Actions → Appliance images → Run workflow** on the branch, and tick **Install this branch's own packages** and the images. The Pi 3/4, Pi 5 and PC images are ticked by default.

- The branch has to be on GitHub, and the run fails unless the `KALINKA_ACOUSTID_APP_KEY` secret [is set](#acoustid-application-key).
- Any signed-in GitHub user can download a run's artifacts while they are kept.
- The packages carry a development version such as `5.27.1~dev37+gabc1234`, above the last release and below the next. The renderer and the browser player are the published ones.
- The images have automatic upgrades off and the Bluetooth input on.
- To put the packages on a streamer you already have, run `sudo apt install --no-install-recommends ./*.deb` on them. Back up `/etc/kalinka` and `/var/lib/kalinka` first: `--allow-downgrades` brings the packages of a release back, but not the data as it was.
- The release is built again from its tag, so tag the commit you tried.

---

## Release the app bundle (server + plugins)

1. Make sure `main` is at the commit you want to ship and the working tree is
   **clean** (a dirty tree produces a `…devN+dirty` version, not a clean one).

2. Tag and push — **one tag releases everything**:
   ```bash
   git tag kalinka-v0.2.0
   git push origin kalinka-v0.2.0
   ```
   Pick `X.Y.Z` by SemVer: MAJOR = breaking server↔client / user-facing change,
   MINOR = backward-compatible feature, PATCH = fixes.

3. Build the `.deb` packages from the tagged commit:
   ```bash
   make build-all-deb      # builds server + all plugins, output in debs/
   ```
   `debs/` is wiped at the start of each build, so it contains only this
   release's artifacts. Every app package will be named `…0.2.0…`; the bundled
   SDK keeps its own SemVer version (e.g. `kalinka-plugin-sdk_3.6.0_all.deb`).

4. Write the release notes. The tag push has `release.yml` publish the release with install instructions and a folded commit log, and nothing that says what changed. Once the workflow has finished, put that above them by hand:
   ```bash
   gh release view kalinka-vX.Y.Z --json body -q .body > generated.md
   $EDITOR highlights.md
   cat highlights.md generated.md > notes.md
   gh release edit kalinka-vX.Y.Z --notes-file notes.md
   ```
   Follow the previous release: a one-line summary, then `## What's new` or `## Fixes` with one bold lead per item telling users what they will notice, then `## Before you upgrade` saying which app and renderer versions it works with. What listeners must act on also goes in [an announcement](#announce-something-in-the-app). Leave out what users cannot see, such as test-only commits; the commit log already lists them.

### Announce something in the app

When listeners must act on a release, put one `> [!IMPORTANT]` callout in its notes. GitHub shows it as a callout, and the app shows the same words under Home's top bar once that release is installed, until the listener follows or closes it:

```markdown
> [!IMPORTANT]
> AcoustID now needs an account of your own. [Connect My Library](kalinka:settings/sources/localfiles)
```

- Keep it to a sentence or two. Only the first callout of a release is announced, and most releases need none.
- A link at the end is where the banner leads: an `https://` page, or `kalinka:settings/<page>`, with a page from the app's [`SettingsDestination`](https://github.com/Kalinka-Player/KalinkaAI/blob/main/lib/data_model/settings_destination.dart) and, for `sources` and `devices`, a module name after it. GitHub shows a `kalinka:` link as plain text. Its label becomes the banner's button, so keep it to two or three words. Without a link, or where a streamer lacks that page, the banner opens the release notes.
- It works in the notes of every line the server follows: `kalinka-v*`, `kalinka-renderer-v*`, `kalinka-transcoder-v*`, `kalinka-supervisor-v*` and the app's own releases.
- Servers read the notes within the hour of a release or an edit, unless **Check for updates** is off. Someone who upgrades past several releases sees each one's announcement in turn. Editing one does not bring it back to those who closed it.

> The version comes from `git describe`, so **build from the tagged commit with
> a clean tree**. Between tags you'll get dev versions like `0.2.1.dev3+g<sha>.dYYYYMMDD`,
> which is expected for development builds but not for a release.

### AcoustID application key

Store Kalinka’s [registered application key](https://acoustid.org/new-application) in the [Actions repository secret](https://github.com/Kalinka-Player/KalinkaPlayer/settings/secrets/actions) `KALINKA_ACOUSTID_APP_KEY`. Never use a personal user key here. Both jobs of `bundle-packages.yml` include the application key in the My Library wheel. Anyone with the Debian or RPM package can read it. The generated file stays out of Git.

If the secret is absent a release warns and builds without a key, and a candidate fails. Those builds and source checkouts show an application key field in My Library. Changing the registered application can require listeners to reconnect.

### The browser UI package (kalinka-web)

The browser player is released independently from the [KalinkaAI repo](https://github.com/Kalinka-Player/KalinkaAI/releases) (versioned by the app, not by `kalinka-v*`); the server serves its bundle from `/usr/share/kalinka-web`. It is **not** attached to server releases — `install-release.sh` fetches the latest `kalinka-web_*_all.deb` straight from the app repo at install time, so the two release cadences are decoupled. The server's update check watches the app's releases too, so a box whose browser player is behind offers the upgrade, and installs it overnight when automatic upgrades are on, without a server release. Nothing to do here when cutting a server release.

The on-device display (`kalinka-kiosk_*_<arch>.deb`, arm64 only for now) comes from the same app releases the same way, but only onto boxes that asked for it (`KALINKA_DISPLAY=1`) or already have it installed.

---

## Promote the website installers

Core upgrades and Supervisor Reinstall both fetch `https://kalinkaplayer.com/install.sh`.
Renderer upgrades fetch `https://kalinkaplayer.com/install-renderer.sh`. The
website pins the scripts and their helpers to a release commit. Publishing a
package still makes that package available immediately to the existing scripts.

Test the candidate script with the current packages and the candidate packages,
including a fresh piped install, an ordinary upgrade, a failed first start and
a successful retry through Supervisor. See [Reinstall recovery](docs/reinstall.md).
After the player release is published, use `tools/pin_installers.py` in the
website checkout to promote its exact commit. Review both launchers and
`_redirects` together. Verify the website responses after deployment.
A site rollback changes the installer used for the next invocation. It cannot
undo package changes or data migrations. Keep an installer that understands
any outstanding repair records available until those repairs finish.

## Release the renderer

1. Tag and push from the commit you want to ship:
   ```bash
   git tag kalinka-renderer-v0.1.0
   git push origin kalinka-renderer-v0.1.0
   ```
   The `renderer-release.yml` workflow builds the debs (Debian 13 and
   Ubuntu 26.04, each on arm64 and amd64), the Fedora 44 RPMs (both
   arches) and the flatpak bundles, and publishes them to the tag's own
   release — never marked "latest" (that slot belongs to `kalinka-v*`).
   The website pins `scripts/install-renderer.sh` to a reviewed release.
   It picks the appropriate deb or rpm for the machine and architecture.

   Publishing this release reaches existing installs on its own:
   `install-release.sh` runs the renderer installer for the machine it is
   on, and the server's update check watches this tag family, so a server
   with auto-upgrade on picks up a renderer release without a `kalinka-v*`
   release to carry it. Renderers on separate boxes still upgrade by
   running the script there.

2. There is no version to bump: the tag is the version.
   `packages/kalinka-renderer/scripts/version.sh` derives it with
   `scripts/tag_version.sh` from the newest `kalinka-renderer-v*` tag
   reachable from the commit. A build of the tagged commit with no local
   changes gets the tag's own version; a build of any later commit, or with
   local changes, gets the next patch with a `~dev` count, such as
   `0.13.1~dev4+gabc1234`, which sorts below the release it leads up to.
   The release workflow hands the build the tag it is building, and CMake
   asks the same script when nothing is passed, so a plain
   `make renderer-build` reports that version too.

Local builds (current distro/arch only, for testing the packaging):
```bash
make renderer-deb    # stripped Release build -> packages/kalinka-renderer/*.deb
make renderer-rpm    # -> packages/kalinka-renderer/*.rpm
```

---

## Release the transcoder

```bash
git tag kalinka-transcoder-v0.1.0
git push origin kalinka-transcoder-v0.1.0
```

`transcoder-release.yml` builds the debs (Debian 13 and Ubuntu 26.04) and the
Fedora 44 RPMs, each for arm64 and amd64, and publishes them to the tag's own
release, never marked "latest". The tag is the version, as for the renderer;
before the first one, a build counts up to `0.1.0`.

`install-release.sh` installs the latest one beside the server, and the server's
update check watches this tag family. The website pins `install-release.sh`, so
boxes get the transcoder once a copy that knows of it is
[promoted](#promote-the-website-installers). Appliance images run the script
from the checkout they are built from. Promote that copy before you build an
image with the transcoder or release a second version of it: on a box that has
one, the server offers the update, and an installer that does not know of the
transcoder never installs it, so the offer never goes away. When a change moves
the transcoder's protocol, release the transcoder and the app bundle together.

```bash
make transcoder-deb    # -> packages/kalinka-transcoder/*.deb
make transcoder-rpm    # -> packages/kalinka-transcoder/*.rpm
```

---

## Release the appliance images

Ready-to-flash images with the whole player already installed — four for the Raspberry Pi (headless, and `-display` with the now-playing screen), built on Debian 13 with rpi-image-gen, and one for x86-64 PCs built on Debian 13 with debootstrap. A sixth, `rpi1-renderer`, carries the renderer alone, for a Pi 1 on Ethernet, built on Raspbian 13 with rpi-image-gen and named by the renderer's version. See [`packages/kalinka-image/README.md`](packages/kalinka-image/README.md) for what is in them and how they are built.

1. Tag and push. The version is the image train's own, not the app bundle's:
   ```bash
   git tag kalinka-image-v1.0.0
   git push origin kalinka-image-v1.0.0
   ```
   `image-release.yml` builds each image on a runner of its own architecture, except the Pi 1's: GitHub has no runner that runs 32-bit ARM code, so that one is built on x86 under qemu. It publishes all six to the tag's own release, never marked "latest".

   The workflow writes the release notes with [`scripts/image-release-notes.sh`](scripts/image-release-notes.sh): the table of images, what the Pi images carry, the checksum line, and links to *Install the server* and *Settings on the card* in [`docs/installation.md`](docs/installation.md) as it stands at the tag. How to write an image and set it up lives in that guide and nowhere else. Keep it out of the notes: a copy there once told PC users something the guide had already corrected. `make test` fails if a heading the notes link to is renamed. It also runs [`scripts/check_release_notes.py`](scripts/check_release_notes.py), which fails when a heading linked from a release workflow, the docs or the guide itself is renamed, when the notes lose the image table, a row for an image the workflow builds or the checksum line, when they link anything but the release's tag, when a step comes back into them, or when the guide names `kalinka-firstboot.conf`, which only the older Debian PC image read, outside its note on those images.

   The workflow writes the notes only when it creates the release, so a rerun leaves a published release's notes as they were; change those by hand:
   ```bash
   bash scripts/image-release-notes.sh kalinka-image-vX.Y.Z > notes.md
   gh release edit kalinka-image-vX.Y.Z --notes-file notes.md
   ```

2. **Pick the app-bundle release to bake in.** The Pi 1 image takes the latest published `kalinka-renderer-v*` instead, whose Raspbian package the renderer release always builds. The tag push installs whatever is the latest published `kalinka-v*` at build time, which is usually what you want. The `-display` images also take `kalinka-kiosk_*_arm64.deb` from the latest app release that has one, the same way the browser player is picked, whatever `kalinka_version` says, and fail to build if no app release has it. To pin a specific one, run the workflow by hand instead (**Actions → Image release → Run workflow**) with `kalinka_version` set; it also takes the existing tag to publish under. The image filename carries the version that actually landed inside it, not the one that was asked for.

3. Cut an image release when the OS side changes — a Debian point release or a Raspberry Pi kernel or firmware worth picking up, a first-boot or partitioning fix — or when the app bundle has moved far enough that a freshly flashed card would otherwise spend its first boot upgrading. Not on every app release: the images auto-upgrade like any other install.

Local builds (the Pi images need podman and run as you, the PC image needs root; `qemu-user-static` under `binfmt_misc` to cross-build):
```bash
make image-rpi234
make image-rpi5
make image-rpi5-display
make image-rpi1-renderer RENDERER_DEB=/absolute/path/to/kalinka-renderer-….raspbian-13.armhf.deb
sudo make image-amd64 KALINKA_VERSION=4.3.2
make image-test
```

---

## Data releases (models, indexes) — never let them become "latest"

Releases that host data assets rather than software (`jamendo-ai-*`,
`clap-onnx-*`) are cut by hand. **Always create them with `--latest=false`**:

```bash
gh release create jamendo-ai-v2 --latest=false --title "…" --notes "…" <assets…>
```

GitHub marks the most recently created release as "latest" by default, and
`/releases/latest` is what the website's download buttons link to and what
`scripts/install-release.sh` users expect — it must always resolve to a
`kalinka-v*` software release. (This went wrong once: `jamendo-ai-v1` was
published a day after `kalinka-v3.2.0` and the download buttons landed users on
sqlite index files.) The release workflow re-pins `--latest` whenever it
publishes a `kalinka-v*` release, but don't rely on publish ordering to fix a
mislabeled data release.

---

## Bump the SDK version

The SDK version lives in **one place**:

- [`packages/kalinka-plugin-sdk/src/kalinka_plugin_sdk/_version.py`](packages/kalinka-plugin-sdk/src/kalinka_plugin_sdk/_version.py) → `__version__`

`pyproject.toml` derives the packaging version from it via
`[tool.setuptools.dynamic] version = {attr = "kalinka_plugin_sdk._version.__version__"}`,
so you never edit the version in two places.

### Minor or patch (backwards compatible — e.g. `3.6.0` → `3.7.0`)
Added an API, fixed a bug, nothing removed/changed:

1. Edit `__version__` in `_version.py` in the same commit as the first API change after a release; an API change before that release ships leaves the number where it is ([When to release](#when-to-release)).
2. Done. Consumers pin `<4`, which already accepts it — **no plugin
   changes, no re-pinning, no rebuild required**. Existing plugins keep working.
   A consumer that starts using the new API raises its own floor, e.g. to
   `>=3.7,<4`, in its `pyproject.toml` and its `control.in` (the server's is
   `DEBIAN/control.in`) and, if it is a plugin, in its `REQUIRES_SDK`.

### Major (breaking — e.g. `3.x` → `4.0.0`)
Removed or changed an existing public API (a protocol change):

1. Edit `__version__` in `_version.py` to `4.0.0`, and move this document's
   worked examples up a major — `test_releasing_sdk_pins.py` fails until you do.
2. Move **every consumer pin** onto the new major, from `>=3,<4` (or a higher minor floor) to `kalinka-plugin-sdk>=4,<5`. Raise both the lower and upper bounds. Each consumer pins twice — `pyproject.toml` for the wheel, `debian/control.in` for the deb — and the deb pin is the one that decides whether `apt` will install the set at all:
   - `packages/kalinka-server/pyproject.toml` and `packages/kalinka-server/DEBIAN/control.in`
   - `packages/kalinka-plugin-localfiles/` — `pyproject.toml` and `debian/control.in`
   - `packages/kalinka-plugin-jamendo/` — likewise
   - `packages/kalinka-plugin-musiccast/` — likewise
   - `packages/kalinka-plugin-dummydevice/` — likewise
   - `packages/kalinka-plugin-upnp/` — likewise
   - `packages/kalinka-plugin-bluetooth/` — likewise
   - the plugin template, so a plugin generated after the bump is born on the new major: `sdk_version_constraint` in `template/cookiecutter-kalinka-plugin/cookiecutter.json` (the generated wheel's pin and `REQUIRES_SDK`) and `template/cookiecutter-kalinka-plugin/{{cookiecutter.plugin_name}}/debian/control.in`. `make test` fails until both accept the new SDK. `template/cookiecutter-kalinka-plugin/README.md` quotes the default three times; move those along with it.
3. Move each plugin's `REQUIRES_SDK` range onto the new major too. This is a
   *second* gate, checked when the plugin is loaded rather than installed: a
   plugin left at `>=3,<4` is not set up and is listed as an error, even when
   an earlier boot's copy of it is still in the venv after pip refused its new
   wheel. The built-in renderer output device declares one too; nothing
   checks it as it loads, but `make test` fails until it admits the new SDK.
4. Update the plugins/server to the new API and confirm they build & run.
5. Release any out-of-tree plugin against the new major — `kalinka-plugin-qobuz`
   lives in its own repo and is not covered by the greps below.
6. Cut a new `kalinka-vX.Y.Z` app release — a protocol break is a server change,
   so the **server version moves with it**. Third-party plugins built for the old
   major won't install against the new server (their `<4` excludes SDK `4.x`).

Find the spots to touch:
```bash
grep -rn 'kalinka-plugin-sdk *[>=<]' packages/*/pyproject.toml   # the consumer wheel pins
grep -rn 'kalinka-plugin-sdk (' packages/*/debian/control.in packages/kalinka-server/DEBIAN/control.in template/*/*/debian/control.in  # the deb pins
grep -n  'sdk_version_constraint' template/*/cookiecutter.json    # the template's wheel pin
grep -n  'sdk_version_constraint\|REQUIRES_SDK = "' template/*/README.md  # the template docs quoting it
grep -rn 'REQUIRES_SDK' packages/*/src --include='*.py'          # the load-time floors
grep -n  '__version__' packages/kalinka-plugin-sdk/src/kalinka_plugin_sdk/_version.py  # the 1 SDK source
```

The SDK ships in the same `make build-all-deb` run as the app bundle; it does
not need a tag or a separate release step.

### Runtime enforcement (startup guard)

Dependency pins only fire when an install goes through the resolver. As a
backstop, the **server checks the installed SDK at startup**: it reads its own
`kalinka-plugin-sdk` requirement (from package metadata — the same `>=3.30,<4`
pin, no second source of truth) and **refuses to start** if the installed SDK
falls outside it. This catches the cases pins can't — `pip install --no-deps`,
`dpkg --force-depends`, or upgrading the SDK in place to a different major.
"No legacy SDK" means the server supports only the SDK **major** it was built
against. As it loads each plugin, the server also checks the plugin's
`REQUIRES_SDK` against the installed SDK: one that excludes it, or declares
nothing it can read, is not set up and shows as an error with the reason.
Both checks live in
[`sdk_compat.py`](packages/kalinka-server/src/kalinka_server/sdk_compat.py).

---

## Quick reference

```bash
# Cut an app release
git tag kalinka-vX.Y.Z && git push origin kalinka-vX.Y.Z
make build-all-deb                       # -> debs/
gh release edit kalinka-vX.Y.Z --notes-file notes.md   # what changed, above the generated notes

# Bump the SDK (minor/patch): edit one line, then rebuild
$EDITOR packages/kalinka-plugin-sdk/src/kalinka_plugin_sdk/_version.py   # __version__
make build-all-deb

# Cut an appliance image release
git tag kalinka-image-vX.Y.Z && git push origin kalinka-image-vX.Y.Z
```

## Rules of thumb

- **One tag per app release** (`kalinka-v*`). Never tag individual packages —
  the renderer and the transcoder are the exceptions, with trains of their own.
- **SemVer picks the digit, the calendar picks the date** — see [When to release](#when-to-release).
- **Clean tree on the tagged commit**, or the version carries a dev/dirty suffix.
- **SDK = one constant.** Minor/patch touches only `_version.py` (plus the
  floor of a consumer that adopts the new API); major also moves every
  consumer pin and each plugin's `REQUIRES_SDK` onto the new major (server,
  bundled plugins, template).
- Compatibility is guaranteed **within a major version only** — that's what the
  `>=N,<N+1` pins encode.
