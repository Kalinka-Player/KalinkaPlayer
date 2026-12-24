#!/usr/bin/env bash
#
# Run by the root-owned kalinka-upgrade.service when the server requests an
# upgrade. The website pins the installer independently of package releases.
# Download the complete launcher before running it.
set -euo pipefail

URL="${KALINKA_INSTALL_SCRIPT_URL:-https://kalinkaplayer.com/install.sh}"

# A directory of its own: the installer runs, as root, any installer beside it.
DIR="$(mktemp -d)"
trap 'rm -rf "$DIR"' EXIT
TMP="$DIR/install.sh"

echo ">> Fetching installer from $URL"
if command -v curl >/dev/null 2>&1; then
  curl -fsSL "$URL" -o "$TMP"
else
  wget -qO "$TMP" "$URL"
fi

bash "$TMP"
