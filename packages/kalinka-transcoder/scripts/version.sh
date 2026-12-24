# shellcheck shell=bash
#
# TRANSCODER_VERSION wins: the release workflow passes the tag it is building.

# shellcheck source=../../../scripts/tag_version.sh
. "$(dirname "${BASH_SOURCE[0]}")/../../../scripts/tag_version.sh"

transcoder_version() {
    if [ -n "${TRANSCODER_VERSION:-}" ]; then
        printf '%s\n' "$TRANSCODER_VERSION"
        return
    fi
    tag_version kalinka-transcoder-v 0.1.0
}
