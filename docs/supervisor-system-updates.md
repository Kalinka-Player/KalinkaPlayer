# Debian package updates from Supervisor

Tested design proposal, 19 December 2026. The [existing control page](supervisor-control.md)
does not implement these actions. Scope is **package maintenance on the installed
Debian codename**. Keep [Kalinka releases and repairs](upgrade-safety.md) separate.
Changing distribution, codename or repositories, package removal, unattended
installation and automatic reboot are outside this operation.

## What the user sees

Add **System updates** on port 8001. **Check for updates** refreshes package
metadata and computes a plan. It installs nothing. Show the time, codename,
installed and candidate versions, origin, why each dependency is included,
security updates, held or deferred packages, download and disk estimates, service
interruptions and likely reboot. Show the highest risk first with reasons and
the remedy. Never label a simulation a guarantee.

| Decision | Offer |
| --- | --- |
| No changes | Show whether anything was held back or could not be checked. |
| Ready | Allow a locally authorized user to confirm this exact plan while idle. |
| Review | Explain the specific risk, require explicit acknowledgement and a maintenance window. If the platform or recovery path is untested, keep it preview-only. |
| Blocked or unknown | Disable Apply. Explain what failed and how to obtain a fresh check or manual repair. No override for a hard block. |

The Debian 13 test would produce this preview.

> **Review required** — 5 security updates, 0 additions, 0 removals.
> Kalinka's 11 packages and Python 3.13 are unchanged. The C runtime will
> change. Playback will stop and services may restart. Review the package
> list, arrange local access and check the reboot recommendation afterwards.

During installation display the last completed phase, current package and
progress, reconnect instructions and a **View log** action. Show **Reboot
recommended** separately and wait for consent. Continue tracking the same
operation after a browser disconnect or Supervisor restart. Distinguish
completed, completed with deferred packages, awaiting reboot verification,
failed before installation, and interrupted or needs repair.

## Decision rules

Apply all rules to the **actual resolved action set**. A blocked action wins
over other results. A failed refresh, missing inventory or unrecognized action
means unknown. A package name alone cannot establish ABI or boot compatibility.

| Risk | Proposed decision |
| --- | --- |
| Signed same-codename maintenance, no sensitive packages or unexpected dependencies | Ready after checks. Review any new dependency and name its parent. |
| Removal of any package, purge, downgrade, unexpected reinstall, change to a held package, essential-package loss, broken dependency or unfinished dpkg state | Block. Show the dependency chain. Do not fix automatically. Preserve existing holds. |
| Any change to `kalinka-*`, an enrolled external plugin, its package owner, or a package replacing or conflicting with protected files | Block. Send the user to the coordinated Kalinka update or manual review. Check installed package and wheel inventories afterwards too. |
| Current default Python changes minor or ABI, base interpreter goes away, new default is uncertain, or required venv support disappears | Block. Require a separately tested Kalinka environment migration with matching wheels before the change. Treat a new parallel minor as blocked until its effect is known. |
| Security revision of the same Python minor, libpython, standard library or venv packages | Review. Confirm the existing interpreter and extension ABI remain supported, stage a recovery option and run the checks below. Do not permanently hold Python. |
| libc, libstdc++, SQLite, OpenSSL, audio libraries, FFmpeg, D-Bus, Bluetooth, systemd, APT or dpkg | Review native and service impact. Block unvalidated transitions affecting the updater itself. Check renderer, audio, database and service readiness afterwards. |
| Kernel, firmware, Pi boot files, initramfs, bootloader or storage drivers | Review only on a validated image with adequate mounted boot space, working fallback boot and local recovery. Otherwise block. Verify after reboot. |
| NetworkManager, Wi-Fi, DHCP, DNS, SSH, mount helpers or remote shares | Warn about losing contact and disappearing media. Require a tested recovery route or block. Inhibit library cleanup until the original mounts return. |
| Security fix held back by dependencies or policy | List the specific outstanding fix even on a successful run. Never silently escalate to full upgrade or drop a hold. |
| Suite drift, unsupported repository or image, failed index, stale plan, inadequate space, unresolved conffile question or conflicting operation | Block and explain the required correction. A changed plan needs fresh approval. |

### Why Python needs a separate check

The [dashboard](../packages/kalinka-supervisor/internal/dashboard/software.go) reads `pyvenv.cfg`.
In a throwaway venv I changed the interpreter link from Python 3.11.18 to
3.15.2. The configuration still said 3.11.18 but the new interpreter could
no longer import a module in the old site-packages. This was a diagnostic
experiment, not a Debian release transition. The packaged Debian 13 venv
linked through `/usr/bin/python3`. Python also documents the [absolute paths
in virtual environments](https://docs.python.org/3.13/library/venv.html).

Capture the base and venv executables, resolved symlinks and package owners,
`sys.version_info`, `sys.base_prefix`, `SOABI`, machine architecture and
site-packages. Check the planned interpreter dependencies and staged symlink
targets, including `python3-minimal`, versioned minimal, stdlib and venv packages.
Compare again after installation. Probe Core and each installed plugin as the
service account with no downloads. Check native extension imports, SQLite and
sqlite-vec, enabled inference libraries, media decoding and `pip check`.
For renderer-only images omit Core probes and check the installed renderer
and its linked libraries instead. A missing expected runtime blocks approval.

## Proposed execution contract

### Authorization and ownership

The current [trusted-LAN API](supervisor-control.md#trust-model) has no login.
An exact Origin check prevents some browser misuse but cannot identify an
administrator. Require local administrative enablement and authenticated,
single-use authorization bound to the device and plan for Apply. Until a
trusted authorization channel exists, offer preview only and require approval
from a local privileged console. Limit and serialize refresh requests.

Keep [Supervisor's sandbox](../packages/kalinka-supervisor/systemd/kalinka-supervisor.service).
Use fixed systemd oneshots and a root-owned helper independent of Core,
its venv and the Python being checked. Give it a minimal environment and
fixed APT configuration. The browser supplies no command, package names,
options, URLs, paths or log filenames. Preserve exact-origin and request
size checks. Never import user wheels under root.

| Proposed operation | Contract |
| --- | --- |
| `POST /system-updates/plan` | Empty request. Return a job ID. Build the immutable plan server-side. |
| `GET /system-updates/{id}` | Return phase, decision, reasons, summary, package changes, expiry, result and reboot state. |
| `POST /system-updates/{id}/apply` | Consume one matching approval for an unexpired plan, including any review acknowledgement. Duplicate submissions return existing status. Conflicting or changed plans return 409. |
| `GET /system-updates/{id}/log?after=N` | Return bounded redacted events by sequence number. Reconnect from the last event. Restrict log access to authorized users. |

### From plan to installation

1. Take a common maintenance lock shared with Core, [existing control actions](../packages/kalinka-supervisor/internal/control/systemd.go),
   plugin installation including `kalinka-plugins.service`, renderer upgrades,
   reinstall, backup, restore, network changes, reboot and scheduled power-off.
   Coordinate with APT timers and unattended upgrades using native package locks
   and a bounded wait. Never delete lock files. Release the planning lock before
   waiting for a user. Reacquire and recheck everything on Apply.
2. Record the image, `VERSION_CODENAME`, architectures, sources and pinning.
   Allow only explicitly supported signed repositories, keys and codenames,
   including the matching security and updates pockets and any validated Pi
   vendor source. A moving `stable` alias is insufficient. Reject unexpected
   release metadata or origins. Require complete, fresh authenticated indexes
   using `apt-get update --error-on=any` and normal
   [APT authentication](https://manpages.debian.org/trixie/apt/apt-secure.8.en.html).
   Check clock, writable filesystems, inodes, `dpkg --audit`, `apt-get check`,
   holds, pending actions, stable power and baseline service health.
3. Resolve the equivalent of `apt-get -s -y --with-new-pkgs --no-remove upgrade`.
   Allow only required reviewed additions. Prefer structured libapt data for
   versions, architectures, origins, dependencies and hashes. Treat the text
   simulation as diagnostics. [APT simulations disable locking](https://manpages.debian.org/trixie/apt/apt-get.8.en.html).
   Never use `dist-upgrade`, `autoremove`, force flags or an automatic dependency
   repair fallback. Reject unrecognized APT hooks or configuration changes.
4. Record the complete expected actions, old and new versions including epochs,
   architectures, package SHA-256 values from authenticated metadata,
   source/index identities, holds, dpkg state, Python facts, policy version
   and expiry in a root-only plan. Estimate peak download, unpack, backup and
   kernel generation space per filesystem, including `/boot/firmware` or the
   EFI partition. Check that required partitions are actually mounted.
5. On authorization re-resolve and compare with the plan. Download into a
   private per-run cache with `--download-only`, verify every artifact, and
   recheck space before stopping playback. Prevent concurrent package jobs.
   Save which services were active, guard automatic restarts of affected
   Kalinka writers and persist the applying phase before invoking dpkg.
   Apply from that cache with `--no-download --no-remove --with-new-pkgs`
   and the same resolver inputs. APT still resolves dependencies at apply time.
6. Require a [version 3 pre-install hook](https://manpages.debian.org/trixie/apt/apt.conf.5.en.html)
   using `DPkg::Pre-Install-Pkgs`. Compare the actual unpack, configure and
   removal actions, old and new versions, architectures and verified archive
   bytes against the approved set before dpkg runs. Reject missing, extra,
   duplicate, downgraded-protocol or unknown actions. Fail closed if the hook
   is unavailable. Discard the protocol's configuration header without logging
   it. Validate multiarch, split transactions and action ordering on each
   supported APT version before enabling those plans.
7. Use a noninteractive frontend with stdin closed and an explicit conffile
   policy. Preserve local changes, record pending configuration merges and
   block packages with unresolved interactive decisions. Package scripts can
   still restart services or fail. [Debian describes the service interruption
   risk](https://www.debian.org/releases/trixie/release-notes/upgrading.en.html).
   Permit cancellation before dpkg starts. Do not kill an active configuration
   step on a timeout or connection loss.
8. Verify actual versions and holds, no unexpected Kalinka changes, empty dpkg
   audit, dependencies and runtime checks. Restore previously active services
   in dependency order and validate identity, modules, storage, renderer,
   network and Supervisor reachability. Use package evidence and reboot markers
   to recommend a reboot. After an authorized reboot, compare boot ID, running
   kernel, mounts and service health before closing the run.

### Logging and interruption

Extend the [existing result and log pattern](../packages/kalinka-supervisor/internal/control/record.go).
Use a durable per-operation directory under `/var/lib/kalinka-supervisor` and
bounded rotated logs under `/var/log/kalinka-supervisor`, with private
permissions. Atomically persist and sync phase changes before irreversible
work. Record the operation and plan IDs, boot ID, timestamp, sequence, phase,
package, versions, risk reason, APT and dpkg status, exit codes, verification
results and next user action. Keep the latest failure through restarts.

Build displayed and downloadable logs from allowlisted structured events.
Escape control characters and HTML, bound line lengths and total storage, and
exclude raw APT configuration, environment, authenticated URLs, credentials,
local file contents and unfiltered maintainer script output. Show a useful
reason even when raw diagnostic output must stay on the device.

| Interruption | Required behaviour |
| --- | --- |
| Bad network, changed plan, bad hash or low space before dpkg | Abort without package changes. Release guards after verifying the baseline. Offer a new check. |
| Client disappears, Supervisor restarts or package scripts restart networking | Worker continues independently. Reconnect using persisted state. Reconcile with the unit and package manager before allowing another run. |
| Power loss, stuck configuration or nonzero dpkg exit | Preserve the journal and logs. On boot inspect locks, audit, partially configured packages and actual versions. Block further updates. Offer a reviewed forward repair or local recovery. Never automatically repeat the plan or downgrade the OS. |
| Packages installed but Kalinka, Python or a mount fails | Record installation and health as separate outcomes. Preserve data and startup guards for unsafe writers. Show the failed check and repair options. A blind reinstall may depend on the same broken Python. |
| Boot or network never returns | Supervisor cannot repair an unreachable device. Require a viable local boot or console recovery path before allowing that risk. |

## Evidence and residual risk

**Actual package run.** In a disposable Debian 13 amd64 container with APT
3.0.4, installed 11 digest-checked release packages. The set comprised Core
and six bundled plugins 5.26.1, SDK 3.28.0, renderer 0.22.0, Supervisor 0.11.0
and web 0.33.1. No kiosk was installed. The resolver selected five security
updates and no additions or removals.

| Packages | Installed → approved and observed |
| --- | --- |
| `libc6`, `libc-bin` | `2.41-12+deb13u5` → `2.41-12+deb13u6` |
| `login.defs`, `passwd` | `1:4.17.4-2` → `1:4.17.5-0+deb13u1` |
| `libzstd1` | `1.5.7+dfsg-1` → `1.5.7+dfsg-1+deb13u1` |

Downloaded the packages, approved the five exact versions and staged hashes,
checked their unpack and configure actions in a version 3 hook, then installed
with downloads disabled. All five resulting versions matched. Kalinka's dpkg
inventory was unchanged. The dpkg audit, APT check, `pip check`, server version
endpoint and identity comparison passed. Used the [install test harness](../tests/install/cases.py)
to run packaged bootstrap and Core before and after, with pip indexes disabled
on restart. Service manager actions were intercepted.

**Negative tests.** With one empty disposable test package on Debian 12
(APT 2.6.1) and Debian 13 (3.0.4), the pre-install guard refused a different
version and unexpected bytes. Version 1 stayed installed in both cases.
The approved version 2 then installed on both systems.

All ten synthetic resolver scenarios produced the same package decisions on
Debian 12 and 13. They used deliberately constructed package metadata, including
a Python transition that does not represent a pending Debian update.

| Synthetic resolver cases | Observation and policy consequence |
| --- | --- |
| Ordinary library and same-minor Python security patch | Both planned normally. Review the interpreter separately. |
| Python 3.13 → 3.14 | APT accepted a new interpreter dependency with no removals. Block the transition. |
| Dependency conflicting with Core | Upgrade held it back. An explicit install simulation proposed removing `kalinka-server` and `--no-remove` refused it. Report held fixes. |
| Isolated Local Files plugin change | APT accepted it. Block all Kalinka changes in the system operation. |
| Kernel metapackage and NetworkManager | APT accepted both, including an additional kernel. Require boot and connectivity review. |
| Hold, downgrade and candidate drift | Held package stayed back, forced downgrade was refused with `-y` and a changed candidate produced a different plan. Require a fresh approval. |

The fixtures test the resolver and a narrow guard. The decisions in the table
are proposed policy. The full worker, authorization, log redaction and UI have
not been implemented or exercised. Existing Supervisor Go tests passed.

**Rollout recommendation.** Ship preview and reason reporting first. Enable
limited maintenance only after end-to-end tests on supported images. Exercise
concurrent APT jobs, modified conffiles, malicious log text, stale approval,
multiarch, full boot partitions, failed maintainer scripts, power cuts, service
restarts, real network recovery, reboot verification, Pi audio and remote
renderers. Test same-minor Python updates with the actual native wheels. The
container used neither a live Pi nor a real reboot. APT cannot predict all
maintainer script effects or guarantee that a new kernel will boot.
