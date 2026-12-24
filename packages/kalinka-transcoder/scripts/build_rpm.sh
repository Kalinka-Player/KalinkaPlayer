#!/bin/bash
# Build the kalinka-transcoder .rpm for this architecture and Fedora release.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."
# shellcheck source=version.sh
. "$SCRIPT_DIR/version.sh"
# shellcheck source=../../../scripts/native_package.sh
. "$SCRIPT_DIR/../../../scripts/native_package.sh"

version=$(transcoder_version)
build_native_rpm kalinka-transcoder "$version"
