#!/bin/bash
# Build the kalinka-transcoder .deb for this architecture and distribution.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."
# shellcheck source=version.sh
. "$SCRIPT_DIR/version.sh"
# shellcheck source=../../../scripts/native_package.sh
. "$SCRIPT_DIR/../../../scripts/native_package.sh"

stage_transcoder() {
    install -D -m 644 -t "$1/usr/lib/systemd/system" scripts/kalinka-transcoder.service
}

version=$(transcoder_version)
build_native_deb kalinka-transcoder "$version" stage_transcoder
