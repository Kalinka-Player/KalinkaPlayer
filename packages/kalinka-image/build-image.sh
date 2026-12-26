#!/usr/bin/env bash
#
# Build a bootable Kalinka Player appliance image: an operating system with the
# server, every first-party plugin, the browser player and the renderer already
# installed and enabled, ready to play as soon as it is powered on.
#
# Usage:
#   sudo ./build-image.sh <target> [kalinka-version]
#
# A target, targets/<name>.sh, names the hardware. It sets TARGET_ARCH (the
# dpkg architecture) and TARGET_BASE, the system Kalinka is installed on; the
# base, lib/base-<name>.sh, says what else a target must provide. TARGET_DISPLAY=1
# adds the now-playing display on an attached screen (lib/display.sh). Every base
# implements the same steps:
#
#   BASE_HOST_TOOLS          host commands the base needs
#   base_check_host          refuse a host that cannot build it
#   base_create_image        $IMAGE attached, root at $ROOTFS, boot mounted
#   base_configure_system    the files a bare root filesystem is missing
#   base_install_packages    the system packages Kalinka runs on
#   base_finish              first-boot machinery and bootloader
#   base_seal                the identities the base regenerates on first boot
#   base_manifest            KEY=VALUE lines naming what the image was built on
#
# Env:
#   IMAGE_KEEP_FAILED   retain scratch files after a failure for diagnosis (default: 0)
#   IMAGE_WORK_DIR      scratch filesystem with room for the image (default: /var/tmp)
#   SUPERVISOR_DEB      prebuilt package; otherwise compile from this checkout
#   TEST_DEBS_DIR       unpublished packages to install over the release
#   IMAGE_SIZE          image size before first-boot growth (default: 4GiB)
#   OUT_DIR             where the .img.xz lands (default: ./out)
#   XZ_LEVEL            xz compression preset (default: -6)
#   GITHUB_TOKEN        optional, raises the GitHub API rate limit
#
# Building for another architecture needs qemu-user-static registered with
# binfmt_misc on the host; the build says so if it is missing.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC2034  # lib/kalinka.sh reads it
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

IMAGE_SIZE="${IMAGE_SIZE:-4GiB}"
OUT_DIR="${OUT_DIR:-$SCRIPT_DIR/out}"
XZ_LEVEL="${XZ_LEVEL:--6}"

for lib in common chroot-aids card-settings display kalinka seal supervisor test-packages; do
  # shellcheck source=/dev/null
  . "$SCRIPT_DIR/lib/$lib.sh"
done

TARGET="${1:-}"
[ -n "$TARGET" ] || die "usage: build-image.sh <target> [kalinka-version]"
[ -r "$SCRIPT_DIR/targets/$TARGET.sh" ] || die "unknown target '$TARGET'"
KALINKA_VERSION="${2:-}"

# Only a target may ask for the display, never the caller's environment.
TARGET_DISPLAY=0
# shellcheck source=/dev/null
. "$SCRIPT_DIR/targets/$TARGET.sh"
[ -r "$SCRIPT_DIR/lib/base-$TARGET_BASE.sh" ] \
  || die "target $TARGET names an unknown base '$TARGET_BASE'"
# shellcheck source=/dev/null
. "$SCRIPT_DIR/lib/base-$TARGET_BASE.sh"

require_root
# Bind mounts must not propagate into the host or another concurrent build.
if [ "${KALINKA_IMAGE_MOUNT_NAMESPACE:-0}" != 1 ]; then
  exec unshare --mount --propagation private \
    env KALINKA_IMAGE_MOUNT_NAMESPACE=1 "$SCRIPT_DIR/build-image.sh" "$@"
fi
require_host_tools sfdisk losetup blkid xz dpkg-deb "${BASE_HOST_TOOLS[@]}"
base_check_host
require_foreign_arch_support "$TARGET_ARCH"

start_work
TEST_DEBS=""
if [ -n "${TEST_DEBS_DIR:-}" ]; then
  TEST_DEBS="$WORK/test-debs"
  stage_test_packages "$TEST_DEBS_DIR" "$TEST_DEBS" "$TARGET_ARCH" "${SUPERVISOR_DEB:-}"
  SUPERVISOR_DEB="${SUPERVISOR_DEB:-$(staged_supervisor "$TEST_DEBS")}"
fi
if [ -z "${SUPERVISOR_DEB:-}" ]; then
  command -v "${GO:-go}" >/dev/null || die 'Go 1.25 or newer is required (or set SUPERVISOR_DEB)'
fi
build_supervisor
base_create_image
mount_chroot_filesystems
snapshot_packages
base_configure_system
use_build_dns
configure_journal
start_build_aids

in_chroot apt-get update --error-on=any
base_install_packages
configure_display_setting "$ROOTFS"
install_kalinka "$KALINKA_VERSION"
install_test_packages "$TEST_DEBS"
verify_kalinka
base_finish
install_supervisor
verify_supervisor
verify_test_packages "$TEST_DEBS"
verify_display
require_no_compiler

stop_build_aids
seal_rootfs
base_seal
zero_fill_free_space
publish_image
