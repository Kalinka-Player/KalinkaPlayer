# Implementation plan for Supervisor Reinstall

Implementation and next steps for [install-release.sh](../scripts/install-release.sh).
The recovery policy is [repair forward](upgrade-safety.md). The user presses
**Reinstall** once the fix is available, even if Core cannot start. The same
action must also repair damaged files at the current version.

Keep the [Supervisor wrapper](../packages/kalinka-supervisor/reinstall.sh),
[systemd unit](../packages/kalinka-supervisor/systemd/kalinka-reinstall.service)
and button unchanged. The wrapper fetches one script with `KALINKA_REINSTALL=1`.
The unit captures its output and maps its exit status to success or failure.
Keep the downloaded entry point self-contained, including when invoked without
a checkout or a working Core venv. Keep [Debian maintenance](supervisor-system-updates.md)
separate.

## Implementation status

Phases 1 and 2 are implemented in this checkout. Players receive the changes
when the installer served at the website is updated. No Supervisor update is
required. The following limits matter when deploying this version.

- A withdrawn release must be unavailable, a draft or a prerelease. An older
  fallback is refused. An independent signed withdrawal feed and signed
  release manifest remain future work. On first repair the available release
  checksums establish the baseline. Later repairs pin hashes in
  `/var/lib/kalinka-repair/inventory.json`. The SDK can be repackaged across
  releases with the same version if the files and permissions inside the
  wheel still match. ZIP timestamps can differ between builds. For the same
  app release the entire SDK package must still match its recorded hash.
- The initial selection comes from dpkg. Later repairs also use the last
  recorded selection. Explicit removals are recognized through dpkg state
  and available APT history. If both records of a removal are gone, a
  previously selected component can be restored. Third-party plugin files
  remain in place. If the external wheels conflict, the installer retries
  them one at a time alongside the compatible ones and reports each failure.
  Repair skips queued optional installs. Core recomputes those needed by
  enabled features on startup. Users may need to request one-off extras again.
- Repair requires package hashes and an exact platform match for an installed
  renderer. It compares the staged server's protocol constants with the tagged
  renderer source. Unsupported source formats stop repair. Web and kiosk
  packages are checked against their release metadata and APT dependencies.
  Browser API compatibility still needs release testing.
- During repair APT may add a required dependency. Updates of existing system
  packages are deferred to system maintenance. Ordinary upgrades check the
  selected bundle before running Supervisor or renderer installers, refuse
  removal of installed plugins and stop on APT failure. If Core is missing
  but an identity or repair record remains, the installer stops for local
  inspection. Only fresh installs retain the fallback
  through `dpkg -i`. The full locked transaction applies to Reinstall.
- The repair hook writes `attempt.json` before stopping Core. A temporary
  systemd condition blocks the restarts requested by package scripts. The
  SDK's outgoing removal script can otherwise uninstall the SDK from the
  prepared environment. The old environment stays at
  `/opt/kalinka/.venv-before-repair` until package and Python checks succeed.
  The first bootstrap sees the verified environment without any more wheels
  or pending installs. A power loss can clear this runtime guard. Persistent boot
  protection and coordination with all writers are phase 3.
- Success currently checks dpkg, Python distributions, dependencies, the
  identity file and the service start. Application readiness, migration
  results and source health are phase 4.

### Verification on disposable systems

The [installation suite](../tests/install/README.md) exercised the existing
Supervisor wrapper with the checkout installer and published packages.
On Debian 13 it refused a held plugin before touching the running setup,
then rebuilt 5.26.1 with the venv deleted. The server answered with pip
indexes disabled and its identity unchanged.

In separate Debian 13 amd64 tests with systemd, the real Reinstall unit
upgraded 5.26.0 to 5.26.1 and repaired 5.26.1 again. This upgrade also
worked after recording a repair of 5.26.0. Both releases ship SDK 3.28.0
with identical files and different wheel timestamps. The journal showed that
the condition blocked package-triggered startup. A downgrade and a held
plugin left the running Core PID unchanged. An intentional UPnP removal
survived repair. A pending ONNX Runtime request was skipped and Core cleared
the one-off request when it rebuilt the queue. The container lacked Bluetooth
hardware and its Bluetooth service failed. Pi hardware, playback and power
loss still require separate tests.

## Target contract visible to the user

| Situation | Result in Supervisor |
| --- | --- |
| Current release is eligible and files are damaged | Reinstall the exact release and rebuild Python, even at equal versions. |
| A compatible newer fix is published | Install its complete supported package set and validate startup. Preserve settings, identity, collections, queue, library and music. |
| The bad release was withdrawn and only older releases remain | Fail before stopping Core. Say which version is installed and that a compatible fix is pending. |
| Preparation fails | Report the cause and the next action. Leave running services, packages and venv untouched. |
| Installation or startup fails | Return failure, identify the last completed phase and say whether retry is safe. Never launch older code against possibly migrated data. |
| Optional functionality is unavailable | Identify each affected feature. A missing required package or failed migration always fails the repair. |

## Delivery order

### 1. Cover the actual button path and reject unsafe targets

Start in [the release installer fixtures](../scripts/tests/test_install_release.py).
These set `KALINKA_REINSTALL=0`. Pair them with [repair tests](../scripts/tests/test_reinstall.py)
that redirect destructive paths to a disposable root or run in an isolated
container. Invoke the real wrapper against the checkout installer. Include Core
down, no usable venv, an intact unit and an existing server ID.

In `install-release.sh`, build a read-only inventory before the first child
installer, package change or service stop. Record installed and unpacked
versions, holds, expected plugins, server identity, platform and any unfinished
repair. Use dpkg metadata even when Python packages cannot be imported.

- Resolve one stable, non-withdrawn target. Compare Debian versions with
  `dpkg --compare-versions`. Refuse anything below the installed or recorded
  migration floor, including explicit tags on an existing player. Check the SDK
  and separately released components on their own version lines. Allow an equal
  version only for known, unchanged release artifacts. If the starting state
  cannot be established, explain what needs inspection.
- Validate each download against the release checksums and `dpkg-deb` control
  fields for name, version and architecture. Reuse the checks in
  [install-supervisor.sh](../scripts/install-supervisor.sh). Reject duplicates,
  unknown assets, absent required packages and version mismatches. Use an
  explicit file list throughout. A directory glob cannot establish completeness.
- Apply the same downgrade and withdrawal checks to ordinary upgrades through
  the shared installer. Preserve fresh installs, explicit versions on a new
  machine and piped invocation.

**Pass when** a withdrawn, incomplete, held, corrupt or older target causes
zero package changes, service stops or venv changes. Test a player already on
the bad version after it disappears from the release feed.

### 2. Resolve all components and preflight the full transaction

Check the selected bundle before invoking child installers on ordinary upgrades.
During repair, stage all selected components together and leave Supervisor in place.

| Component | Proposed repair policy |
| --- | --- |
| Core, SDK and first-party plugins | Require Core, the release's exact SDK and every expected bundled plugin. Preserve the installed selection, including disabled plugins. Restore accidentally missing packages from the last verified inventory. Respect intentional removals. |
| Unsupported or absent components | On older players without a saved inventory, start from dpkg membership and platform support. Report any ambiguity. Keep the Debian 12 Bluetooth exception when already absent. Never silently drop an installed plugin. |
| Web, kiosk and local renderer | Reinstall previously selected components at verified compatible versions. Resolve them once. Stage the Debian renderer package without running its current independent APT install. Validate protocol compatibility before Core starts. Leave remote renderers and boot configuration alone. |
| Supervisor | Leave the working recovery service in place during repair. Retain its existing upgrade path outside Reinstall. |
| Third-party plugins and optional dependencies | Preserve configuration and known installed extras. Check SDK, Python, native wheels and pending requests. Report incompatible external plugins separately so one cannot prevent Core recovery. Avoid replaying pending changes during repair. |

Simulate the exact planned install with `--reinstall`, `--no-install-recommends`
and `--no-remove`. Check package-manager health, disk and inode headroom,
Python and venv support, and expected dependency changes. Stage package and
wheel downloads before stopping Core. Revalidate the approved actions at
apply time under APT's locks, including new dependencies and interpreter
changes. Use the [tested APT guard approach](supervisor-system-updates.md#from-plan-to-installation).

Remove the `dpkg -i` plus unrestricted `apt-get -f install` fallback from
repair. Do not silently skip an installed plugin, change a hold, remove a
package or switch Python minor versions. A transient download or lock failure
may retry before mutation. A partial dpkg failure requires reconciliation.

**Pass when** simulated removal, dependency conflict, changed plan, stale
package index, missing wheel or insufficient space is caught before disruption.
A healthy same-version repair still reinstalls the selected files.

### 3. Prevent early startup and preserve a usable Python environment

Coordinate the installer with [postinst](../packages/kalinka-server/DEBIAN/postinst),
[bootstrap.sh](../packages/kalinka-server/scripts/bootstrap.sh) and
[kalinka.service](../packages/kalinka-server/scripts/kalinka.service).
Postinst requests a restart of Core and the wheel trigger can request a second
restart. The temporary condition in the repair path cannot protect a machine
that loses power.

1. Serialize Reinstall with ordinary upgrades, plugin operations and renderer
   installs. Check existing jobs and requests. Use a common maintenance lock
   in all mutating helpers. Keep APT's own locks. Prevent the path units
   reactivated by postinst from starting queued work in the middle of repair.
2. Persist a root-owned journal outside Core's writable directories with the
   initial inventory, target versions and hashes, original service state and
   current phase. Write each phase durably before its first possible mutation.
   On re-entry inspect this journal first. Retain the original inventory
   across retries, especially when dpkg currently shows only half the set.
3. Install a persistent systemd start guard before stopping Core. Check that
   the stop succeeded. Use a condition drop-in for already deployed packages
   and teach subsequent postinst and trigger scripts to defer restarts to the
   installer. Keep Supervisor and its Reinstall unit available.
4. Replace the unconditional deletion of `/opt/kalinka/venv`. Resolve and
   trial-install the required wheels in isolation first. Save the old venv by
   same-filesystem rename after Core stops. Build the replacement **at its
   final path** from staged wheels with network access disabled. Check the
   actual distributions, SDK constraints, entry point and `pip check`.
   Prevent normal bootstrap from substituting stale higher-version wheels,
   skipping required ones or resolving again during first start.
5. Check every required dpkg version and configured state. Record the highest
   version that may have written data before any writer runs, including
   package scripts that may migrate state. Release the start guard for one
   controlled startup only after package and runtime checks pass. Keep queued
   work paused until verification finishes.

| Last phase reached | Failure handling on this run or next Reinstall |
| --- | --- |
| Staging only | Discard incomplete downloads. Keep the original installation. |
| Core stopped, original package set demonstrably unchanged, no new writer | Restore the original venv at its original path if moved. Restore prior service state. |
| Package changes started, state incomplete | Keep unsafe startup blocked. Compare the journal with dpkg. Resume only a verified compatible plan. Report manual package repair if the package manager cannot proceed safely. |
| A new writer may have run | Keep new data and the version floor. Resume a supported idempotent migration or install a higher corrective patch. Never restore older settings, databases or code automatically. |

**Pass when** terminating the installer at each phase and rebooting never
starts a mixed installation. A subsequent Reinstall must either complete
safely or explain precisely why it cannot. Include real systemd tests because
the [container harness](../tests/install/README.md) normally records unit
requests instead of executing them.

### 4. Report success only after Core is usable

Use a bounded readiness poll after startup, independent of the time needed
for package installation. Respect the configured interface and port. Check
the expected service process stays up without restart loops. Query the
[Core endpoints](../packages/kalinka-server/src/kalinka_server/server.py).

- `/server/version` must report the target build and compatible API.
- `/renderer/sessions` must report the original server ID. An offline remote
  renderer is allowed. Check an expected local renderer separately.
- `/server/modules` must account for enabled sources. Distinguish a broken
  import or inaccessible local database from a temporarily offline service.
  Do not require all optional models, network shares or credentials to be ready.
- Have Core validate the effective configuration, store versions, migration
  results and library roots **before** enabling scan cleanup. Expose failures
  through a minimal local readiness result. An API response alone cannot
  detect a silently reset music folder. Leave resumable embedding work in
  the background.

Use the existing log and exit contract. Emit concise phase lines and finish
with the target, outcome, failed component and next action. Keep the summary
at the end because [Supervisor reads the tail](../packages/kalinka-supervisor/internal/control/record.go).
Exclude tokens, secrets and settings. Return zero and print `Done` only after
required checks succeed. Preserve the failure code through cleanup. Save the
verified inventory separately from the in-progress journal.

**Pass when** wrong identity, wrong version, partial plugin installation,
failed migration and a crash loop all produce a failed Supervisor result.
An offline NAS or a pending CLAP rebuild alone must not prevent repair.

## Shipping and release tests

- **Website installer first.** Ship repair fixtures, version and inventory
  checks, checksum verification, strict APT refusal and accurate exit status
  against currently deployed releases. Test both the downloaded script and
  checkout versions. Avoid requiring a new Core endpoint on an old release.
- **Coordinated package release.** Ship the journal, boot guards, strict
  bootstrap and migration readiness together. Use the same protections for
  upgrades on existing players so a broken upgrade cannot destroy the evidence
  Reinstall needs. Keep supported fresh-install exceptions covered separately.
- **Release publishing.** Update [release.yml](../.github/workflows/release.yml)
  to upload and verify the complete set in draft before publication. Reject
  replacement of published bytes. Publish a versioned manifest of required
  packages, supported migrations, component compatibility and hashes, with
  signed withdrawal information shared by the installer and Core's update
  checker. Existing `SHA256SUMS` can detect corrupt downloads during transition.
  Checksums from the same release do not independently authenticate a publisher.
- **End-to-end gate.** Extend [tests/install/cases.py](../tests/install/cases.py)
  with an equal-version repair, direct upgrade to a fix, repair after a bad
  first start and repair after a partial migration. Seed a non-default library,
  disabled plugin, favourite, playlist, queue and identity. Verify them after
  repair and again after reboot. Run on disposable Debian 12 and 13 systems
  and a representative Pi image before enabling the new path broadly.

Update the [Reinstall documentation](supervisor-control.md) as behaviour ships.
The current button depends on Core's unit still being present and the
streamer's identity being available. Missing units, a broken system Python,
unusable APT or loss of network access may require local recovery. Supporting
those cases would be a separate recovery feature.
