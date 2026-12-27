---
name: release-system-test
description: Run the pre-release system test. It builds every changed component (server bundle, renderer, transcoder, supervisor, web player) as the next release, upgrades a used streamer to it through Kalinka's own update, builds a fresh image from it, and runs the regression protocol on both (database consistency, settings migration, search, Smart Search, filters, browsing, playback, renderer switching). Use when the user asks to "test the release", "run the system test before the release", "test the upgrade", "check that updating works", "sign off a release", "test the new image", "test the Pi", "test the release on a Raspberry Pi", or asks what is left to test before tagging. Publishes nothing. Not for the localfiles full-stack test (make system-test) or the end-to-end tests (make e2e-test).
---

# release-system-test

Answers one question: can this commit be released? It runs `tests/release/run.py`, reads the report, finds out why anything failed, and hands the user what only a person can check.

Read `tests/release/README.md` for how it works and `tests/release/PROTOCOL.md` for the items. Don't restate them to the user.

## Rules

- **Never tag, push, publish or release.** The test needs none of it. The user decides that after reading the result.
- **Test committed code.** The build takes a commit, so uncommitted changes are not in it. Say so if there are any, and name the commit tested.
- **Never print a credential.** The AcoustID application key goes in through `--acoustid-app-key <file>`. Don't open that file, and don't use a personal user key for it.
- **A failed check is not explained until its cause is known.** Don't loosen a check, rerun until it passes, or call it flaky without evidence.

## 1. Decide what to test

```bash
git status --short; git log -1 --oneline
git fetch --tags origin
```

The commit is normally `origin/main`, given as `--ref`. Ask only if it is unclear which one is meant. Then check what the release changes, because the test can only find a lost migration that it set up beforehand:

```bash
git diff --stat <last kalinka-v tag>..<ref> -- '*db_schema.py' '*config_model.py' '*renderer_prefs.py' '*config_overrides.py' '*store.py' scripts/install-*.sh
```

For each change to a stored setting, file or table, look for it in `tests/release/owner.py` and the `D` and `S` checks. **If it isn't there, add it before running**: the old version has to have the data for the upgrade to migrate.

If `scripts/install-*.sh` changed, plan to run the upgrade stage twice, the second time with `--published-installer`. The report keeps both.

## 2. Run it

```bash
.venv/bin/python tests/release/run.py all --ref <commit> --app ~/Source/KalinkaAI
```

Run it in the background with its output in a file. Add `--acoustid-app-key <file>` if the user gave one. If a stage stops with an error, fix the cause and run that stage and the ones after it by name; the earlier ones are kept.

### On a Raspberry Pi

```bash
.venv/bin/python tests/release/run.py all --box --ref <commit> --app ~/Source/KalinkaAI
```

It needs no one at the Pi: the board is recognised, writes its own card and is listened to over the network. Don't hand the user steps the tool does.

- **It erases the Pi's card.** Name the address and the board, and get a yes for that Pi before the first run in a conversation. A box that lacks the test's login is refused; never work around that.
- **With `--as-found` nothing is written to its card**: the installation it has is used and upgraded, and the new image is not tested. Use it when the user wants the upgrade without re-flashing. Afterwards the Pi keeps the candidate and the test's music and settings, plays into the loopback device and holds a made-up AcoustID key. Say so, and offer to undo it.
- **If it says the Pi does not answer to the test's login**, the Pi has not been introduced. Run `run.py card` and tell the user to copy the one file it names onto the card's boot partition and start the Pi. That is needed once.
- **Other streamers on the network stay out of it.** While a stage runs, the Pi reaches only this computer, the router and the internet. If the upgrade stops because another device's renderer is connected, find out why it got through; never upgrade past it, as that device would be upgraded too.
- **There is no baseline on a Pi.** Look for a failure in the report of a run on virtual machines before calling it a regression.
- **If it stopped while the card was being written**, the Pi still answers from memory. Tell the user to leave it switched on, and run `seed` or `fresh` again, whichever it was. Only a Pi that lost its power meanwhile needs a card written by hand.

## 3. Read the result

Open `tmp/release-test/REPORT.md`, or `tmp/release-test-pi/REPORT.md` for a Pi. For every failure, compare with the baseline column first, then work out which of these it is, with evidence from the work folder:

| Kind | How to tell | What to do |
|---|---|---|
| **Regression** | Passed on baseline, fails after | Find the commit (`git log <tag>..<ref> -- <path>`), show the user, offer a fix with a unit test |
| **Lost data or setting** | Any `D` or `S` item | Always blocks the release, whatever its size |
| **Known fault** | Fails on baseline too | Report it separately. It doesn't block by itself |
| **Fault of the test** | The box did the right thing | Fix the check and say so |

A regression found here needs a unit test where the fault is, not only this test.

## 4. Report

Lead with the verdict: ready, or not and why. Then, briefly:

- what was tested: the commit, and each component's version
- failures, by kind, each with its cause
- what was **not** tested: the report's "Not checked" list, and the protocol's "Left out for now"
- the manual items (`M1`–`M12`) that this release touches, chosen from the diff, with the reason for each. Say which can be skipped and why

Don't call a release ready while manual items that apply are open. Say it passed the automated part.
