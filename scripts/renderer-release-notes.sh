#!/usr/bin/env bash
#
# Print the notes for a kalinka-renderer-v* release from the packages gathered
# for it. They name only the Flatpak bundles the release directory holds: notes
# promising both once sent amd64 users to a bundle the release did not have.
#
# The repository is GITHUB_REPOSITORY's, as in the workflow, so a fork's
# notes point at the fork.
#
# Usage: bash scripts/renderer-release-notes.sh kalinka-renderer-vX.Y.Z release/ > notes.md
set -euo pipefail

usage() {
  echo "usage: $0 kalinka-renderer-vX.Y.Z <release directory>" >&2
  exit 2
}

tag="${1:-}"
release="${2:-}"
case "$tag" in
  kalinka-renderer-v?*) ;;
  *) usage ;;
esac
[ -d "$release" ] || usage
version="${tag#kalinka-renderer-v}"
repo="${GITHUB_REPOSITORY:-Kalinka-Player/KalinkaPlayer}"

cat <<EOF
Network audio renderer for the Kalinka Music Player: runs on a
speaker-attached box, discovers your Kalinka server over mDNS and
plays through the local ALSA device.

## Install

\`\`\`sh
curl -fsSL https://raw.githubusercontent.com/$repo/main/scripts/install-renderer.sh | sudo bash -s -- $version
\`\`\`

Picks the right package for this machine — deb on Debian/Ubuntu, rpm
on Fedora — and installs it (drop the \`-s -- $version\` to always get
the latest renderer release instead). Where none fits, as on Ubuntu
24.04, it names this release's Flatpak bundle for the machine, if any.

**Manual install — Debian 13 / Raspberry Pi OS or Ubuntu 26.04, arm64 or amd64,
or 32-bit Raspberry Pi OS (armhf):**
download the \`.deb\` whose name carries your distro and architecture
(e.g. \`kalinka-renderer-$version.debian-13.arm64.deb\`) and
\`sudo apt install ./kalinka-renderer-*.deb\`. The debs are not
interchangeable between distros — each links its own library versions.

**Fedora:** download the matching \`.rpm\` and \`sudo dnf install ./kalinka-renderer-*.rpm\`.

The deb/rpm install a systemd service that starts immediately and on
every boot.

EOF

bundles=()
missing=()
for arch in x86_64 aarch64; do
  if [ -s "$release/kalinka-renderer-$arch.flatpak" ]; then
    bundles+=("\`kalinka-renderer-$arch.flatpak\`")
  else
    missing+=("$arch")
  fi
done

if [ ${#bundles[@]} -eq 0 ]; then
  echo "**Flatpak:** this release has no bundle for x86_64 or aarch64."
else
  carries="${bundles[0]}${bundles[1]:+ and ${bundles[1]}}"
  printf '**Flatpak (any distro, Ubuntu 24.04 included):** this release carries %s%s.' \
    "$carries" "${missing[0]:+, and no bundle for ${missing[0]}}"
  printf ' Install the one for your machine with `flatpak install --user ./kalinka-renderer-$(uname -m).flatpak`, then `flatpak run io.github.Kalinka_Player.KalinkaRenderer`.'
  printf ' It needs the Flathub remote for its runtime and cannot register a system service: [the Flatpak README](https://github.com/%s/blob/main/packages/kalinka-renderer/flatpak/README.md) has the systemd user unit.\n' \
    "$repo"
fi

cat <<'EOF'

Verify downloads with `sha256sum -c SHA256SUMS --ignore-missing`.
EOF
