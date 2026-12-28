# Release system test

Tests a release before it exists. It builds what the next release would publish, upgrades a streamer someone has been using, builds a new image, and checks both. [PROTOCOL.md](PROTOCOL.md) lists what is checked and what is left to a person.

```
make release-test
```

That runs every stage on virtual machines on this computer and writes `tmp/release-test/REPORT.md`. Nothing is tagged, pushed or uploaded, and no other streamer is offered anything.

## How an unreleased version can be upgraded to

The streamer under test is not told that this is a test. It runs the published image, unchanged. For the length of a stage, its `/etc/hosts` sends github.com, api.github.com, raw.githubusercontent.com and kalinkaplayer.com to `release_host.py` on this computer, with a certificate made for the run. That server passes on what the real sites say and puts the candidate's releases first once they are "published". So the update is found, offered, downloaded and installed by the same code that does it for users, down to the checksums.

Each component that changed since its last tag gets its next minor version. Use `--train bundle=5.27.1` to name one, or `--skip-train renderer` to keep the version users have. What has not changed is taken from its published release.

## What it needs

- KVM, QEMU and OVMF, podman, mtools, sfdisk, ffmpeg, OpenSSL, `gh` signed in, and the development venv (`make dev-setup`). The Supervisor is built with Go, and the web player with Flutter.
- Half of the CPUs for compiling; the build leaves the rest alone.
- About 10 GB of free memory, and 15 GB of disk on a filesystem with reflinks (btrfs, XFS). Without them the disks are full copies and take several times that.
- The network: the published image, the models and two albums from the Internet Archive are downloaded once into `~/.cache/kalinka-release-test` and `~/.cache/kalinka-system-test`.
- A checkout of the app next to this one for the web player: `make release-test APP=~/Source/KalinkaAI`. Without it the web player stays at the version users have.

## Stages

On virtual machines every state is a disk of its own, so a stage can be run again without the ones before it. Several can be named at once, such as `run.py image fresh`.

| Command | What it does |
|---|---|
| `run.py build` | Builds the packages of everything that changed, from committed code. This drops the results and the image of the build before |
| `run.py seed` | Starts the published image, fills it with music, settings, favourites, collections and a queue, and makes a backup |
| `run.py baseline` | Runs the checks on it, so what already fails is known |
| `run.py upgrade` | Upgrades it through Kalinka's own update and checks it |
| `run.py image` | Builds the candidate's PC image with the release's own image build |
| `run.py fresh` | Starts that image, checks it, restores the old box's backup and checks again |
| `run.py report` | Writes the report again from the results kept, without a box |

`-k <expression>` runs only the checks pytest selects by it, for example `run.py upgrade -k share`. The other checks of that stage keep the result they had.

`--published-installer` upgrades with the installer the website serves today. Until someone [promotes the new one](../../RELEASING.md#promote-the-website-installers), that is what users get, so run the upgrade stage both ways when `scripts/install-*.sh` changed. The report has a column for each.

`--acoustid-app-key <file>` includes the AcoustID application key, as release builds do. The file is read, never logged. Without it, account linking is not tested. With it, the logs are searched for that key too.

## On a Raspberry Pi

```
make release-test APP=~/Source/KalinkaAI ARGS=--box
```

That runs the same test on a Pi 3, 4, 5 or Zero 2 W set aside for it, with nobody near it. **It erases the Pi's card, twice.** Its work folder is `tmp/release-test-pi`, so the virtual machines' results stay. It finds out which board it is, builds the packages for it, has the Pi write the published image to its own card, uses and upgrades it, builds the new image and has the Pi write that one. Emulating a Pi's processor makes the build slow.

**Introduce the Pi once.** Connect it by Ethernet, with a card that runs a Kalinka image from 4.3.0 on, then:

1. Run `run.py card`. It names a `custom.toml`.
2. Copy that file onto the card's boot partition, put the card back and start the Pi.

From then on the Pi answers as `kalinka-test.local`; give another address as `--box <address>`. The login stays in `~/.local/share/kalinka-release-test`, and every image the test writes gets it too. A box that does not know this login is never written to, whatever other keys you have for it. Keys already on it stay.

**To upgrade the installation a Pi has**, add `--as-found`. Nothing is written to its card: it gets the test's music and settings, is upgraded through Kalinka's own update and is checked. The new image is not tested. Use it on an installation nobody has set up yet, as the checks count what the library holds.

What is different from the virtual machines:

- **Other Kalinka devices:** every renderer connects to every server on its network, and a server upgrades them all before itself. So while a stage runs, the Pi reaches only this computer, the router and the internet, and no phone or other streamer reaches the Pi. The stage does not start unless the Pi's own routing confirms that. The upgrade is not started while someone else's renderer is connected. If this computer goes down in the middle of a stage, the Pi stays apart until the next stage ends or `systemctl disable --now kalinka-release-test-apart` is run on it.
- **Writing the card:** `flash.py` moves what it needs into memory, shuts the old system's filesystems down, writes the image over SSH and reads it back. A lost connection is waited for. If the test gives up, leave the Pi switched on and run the stage again: it still answers from memory. If the power goes meanwhile, write a card by hand and introduce the Pi again.
- **Sound:** the renderer plays into ALSA's loopback device, which is recorded over SSH. No DAC is needed, and none is tested. The device takes 44.1 kHz only, so the server converts everything else.
- **No baseline:** the Pi has one card, and the checks change it. Compare with a run on virtual machines to tell a known fault from a new one. To run `upgrade` again, run `seed` first.
- **The new image** is built from the candidate's packages with `TEST_DEBS_DIR`, so it has automatic upgrades off and Bluetooth on, which the checks allow for.

## When something fails

`REPORT.md` shows each failure with what was expected. It is also written when a stage stops with an error, and then says what was not checked. The rest is in the work folder:

- `disks/<box>-run/` has the console output and, when a box did not start, a picture of its screen.
- `release-host.jsonl` has every request the box made and whether the candidate or the real site answered it.
- `image/amd64/build.log`, or a Pi's such as `image/rpi5-arm64/build.log`, is the image build's output, and `logs/` has the package builds'.
- `state-before.json` and `state-after.json` are the databases and settings. Credentials in them are salted hashes.
- `login/id_ed25519` is the key for `root` on every box of this run.

The disks stay after a run, so `disks/upgraded.qcow2` can be started again in QEMU to look at the box itself.

## Adding a check

Write it in `checks/`, mark it with its item, and add the item to PROTOCOL.md; a unit test compares the two. Use `@pytest.mark.stages(...)` when it only makes sense on some boxes and `@pytest.mark.since("5.28.0")` when users don't have the feature yet. When a release migrates something, have `owner.py` set it up on the old version, or the migration has nothing to migrate.
