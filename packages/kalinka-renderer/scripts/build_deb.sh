#!/bin/bash
# Build the kalinka-renderer .deb for this architecture and distribution.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."
# shellcheck source=version.sh
. "$SCRIPT_DIR/version.sh"
# shellcheck source=../../../scripts/native_package.sh
. "$SCRIPT_DIR/../../../scripts/native_package.sh"

stage_renderer() {
    local units="$1/usr/lib/systemd/system"
    install -D -m 644 -t "$units" scripts/kalinka-renderer.service
    # The upgrade plane: the renderer asks by touching a file, root does the work.
    install -m 644 -t "$units" scripts/kalinka-renderer-upgrade.path \
        scripts/kalinka-renderer-upgrade.service
    # Shipped inert: enabling it is how a box opts into upgrading without a Core.
    install -m 644 -t "$units" scripts/kalinka-renderer-upgrade.timer
    install -D -m 755 scripts/upgrade-renderer.sh "$1/opt/kalinka/upgrade-renderer.sh"
}

version=$(renderer_version)
build_native_deb kalinka-renderer "$version" stage_renderer
