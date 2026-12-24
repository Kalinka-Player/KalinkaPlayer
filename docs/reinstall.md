# Reinstall recovery

Supervisor downloads the website installer and sets `KALINKA_REINSTALL=1`.
The website promotes an installer separately from package releases. These
instructions describe the installer in this checkout.

## Which release can run

Every normal install and upgrade records the planned package versions in
`/var/lib/kalinka-repair/versions.json` before submitting the bundle to APT.
A maintainer script can start Core before APT reports an error. Even a failed
install can therefore require the same version or a newer one on retry.
The version record survives removal of Core and its dependencies.

Reinstall compares the target to that record, dpkg, the last successful repair
(`inventory.json`) and any interrupted repair (`attempt.json`). Each comparison
can veto the target. If a release was withdrawn, publish a compatible fix under
a higher version. An older Core can ignore encrypted settings and rebuild an
index against the wrong music folder. A package downgrade cannot restore the
earlier settings or database.

On a first repair, dpkg identifies installed components. A previous repair can
also supply missing components. Explicit removals are recognized from dpkg and
available APT history. Missing history can make intent ambiguous. If Core and
the records needed to identify the installation are gone, inspect it locally.

## What happens on failure

Before the first package change the installer verifies the archives, APT plan,
Python wheels and available space. It checks the final transaction again under
APT's locks. A failed preflight leaves Core running if it was running before.
The installer uses the target's constraints from 5.27.0 onward. Older releases
predate that file. Incompatible external wheels can be omitted from the new
environment. Review the log for skipped plugins and request one-off optional
packages again if necessary.

The installer writes a persistent systemd condition and an attempt record before
stopping Core. The previous environment stays at `/opt/kalinka/.venv-before-repair`.
The temporary systemd override permits startup only while the installer holds
a unique file open for that start. A leftover override cannot authorize a later
restart after the installer exits. The override disappears on reboot.

Preflight checks the configured IPv4 interface and port, then verifies them
again before stopping Core. After startup the installer checks the version at
`/server/version` and the player ID at `/renderer/sessions`. Both must match
for at least three seconds with the same running process. The startup check
times out after three minutes. It cannot establish that migrations or playback
succeeded.

On failure, read `/var/log/kalinka-supervisor/reinstall.log`, inspect
`journalctl -u kalinka.service` and run `dpkg --audit`. Resolve the reported
problem before retrying **Reinstall**. If dpkg reports an interrupted transaction,
inspect the actual package versions and resolve it before retrying. Preserve
the records, saved environment and startup guard. Moving the old environment
back by hand could run an older writer against changed data.

The lock serializes these installer runs. Independent package-manager commands,
plugin operations and operating system changes still need to be scheduled
separately. Release hashes come from the publication channel. Keep backups of
user data and recovery keys before changing releases.
