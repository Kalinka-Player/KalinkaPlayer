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

- KVM, QEMU and OVMF, podman, mtools, ffmpeg, OpenSSL, `gh` signed in, and the development venv (`make dev-setup`). The Supervisor is built with Go, and the web player with Flutter.
- Half of the CPUs for compiling; the build leaves the rest alone.
- About 10 GB of free memory, and 15 GB of disk on a filesystem with reflinks (btrfs, XFS). Without them the disks are full copies and take several times that.
- The network: the published image, the models and two albums from the Internet Archive are downloaded once into `~/.cache/kalinka-release-test` and `~/.cache/kalinka-system-test`.
- A checkout of the app next to this one for the web player: `make release-test APP=~/Source/KalinkaAI`. Without it the web player stays at the version users have.

## Stages

Every state is a disk of its own, so a stage can be run again without the ones before it.

| Command | What it does |
|---|---|
| `run.py build` | Builds the packages of everything that changed, from committed code. This drops the results and the image of the build before |
| `run.py seed` | Starts the published image, fills it with music, settings, favourites, collections and a queue, and makes a backup |
| `run.py baseline` | Runs the checks on it, so what already fails is known |
| `run.py upgrade` | Upgrades it through Kalinka's own update and checks it |
| `run.py image` | Builds the candidate's PC image with the release's own image build |
| `run.py fresh` | Starts that image, checks it, restores the old box's backup and checks again |
| `run.py report` | Writes the report again from the results kept |

`-k <expression>` runs only the checks pytest selects by it, for example `run.py upgrade -k share`. The other checks of that stage keep the result they had.

`--published-installer` upgrades with the installer the website serves today. Until someone [promotes the new one](../../RELEASING.md#promote-the-website-installers), that is what users get, so run the upgrade stage both ways when `scripts/install-*.sh` changed. The report has a column for each.

`--acoustid-app-key <file>` includes the AcoustID application key, as release builds do. The file is read, never logged. Without it, account linking is not tested. With it, the logs are searched for that key too.

## On a Raspberry Pi

A Pi has a sound card nobody records and one card, so the playback checks that listen are left to you, and the stages follow each other. Use a spare card.

1. Build the packages for it: `run.py build --arch arm64 --work tmp/release-test-pi`. Emulating a Pi's processor makes this slow.
2. Run `run.py card --work tmp/release-test-pi`, write the published image to the card, and copy the files it names onto the card's boot partition.
3. Start the Pi, then run `run.py seed` and `run.py upgrade` with `--box <address> --arch arm64 --work tmp/release-test-pi`.
4. Build the new image from the same packages, for example `make image-rpi5 TEST_DEBS_DIR=$PWD/tmp/release-test-pi/candidate/packages`. That folder also has the published package of whatever did not change. An image built this way has automatic upgrades off and Bluetooth on, which the checks allow for.
5. Write it to the card, run `run.py card` again, as the card now also needs the old one's recovery key, and copy the files over. Then run `run.py fresh` with the same options.

The baseline stage runs on virtual machines only.

## When something fails

`REPORT.md` shows each failure with what was expected. It is also written when a stage stops with an error, and then says what was not checked. The rest is in the work folder:

- `disks/<box>-run/` has the console output and, when a box did not start, a picture of its screen.
- `release-host.jsonl` has every request the box made and whether the candidate or the real site answered it.
- `image/build.log` is the image build's output, and `logs/` has the package builds'.
- `state-before.json` and `state-after.json` are the databases and settings. Credentials in them are salted hashes.
- `login/id_ed25519` is the key for `root` on every box of this run.

The disks stay after a run, so `disks/upgraded.qcow2` can be started again in QEMU to look at the box itself.

## Adding a check

Write it in `checks/`, mark it with its item, and add the item to PROTOCOL.md; a unit test compares the two. Use `@pytest.mark.stages(...)` when it only makes sense on some boxes and `@pytest.mark.since("5.28.0")` when users don't have the feature yet. When a release migrates something, have `owner.py` set it up on the old version, or the migration has nothing to migrate.
