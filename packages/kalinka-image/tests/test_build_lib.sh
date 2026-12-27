#!/usr/bin/env bash
#
# The pieces of the build shared by every base that can be checked without
# root: the published file name, putting the image's own resolv.conf back, the
# overlay's modes, reading unit links, finding a compiler that came in, and
# sealing the server's id out.
set -uo pipefail

TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG_DIR="$(dirname "$TESTS_DIR")"
# shellcheck source=helpers.sh
. "$TESTS_DIR/helpers.sh"
for lib in common chroot-aids kalinka seal; do
  # shellcheck source=/dev/null
  . "$PKG_DIR/lib/$lib.sh"
done

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
ROOTFS="$WORK/rootfs"

echo "  -- image names"
assert_eq "a PC is named by its architecture alone" \
  "$(image_name 5.1.0 amd64 amd64)" "kalinka-5.1.0-amd64.img"
assert_eq "a board by its target and architecture" \
  "$(image_name 5.1.0 rpi234 arm64)" "kalinka-5.1.0-rpi234-arm64.img"
assert_eq "a display variant by its whole target name" \
  "$(image_name 5.1.0 rpi5-display arm64)" "kalinka-5.1.0-rpi5-display-arm64.img"
assert_eq "the renderer image by the renderer's version" \
  "$(image_name 0.12.0 rpi1-renderer armhf)" "kalinka-0.12.0-rpi1-renderer-armhf.img"

echo "  -- the manifest"
write_manifest "$WORK/m.json" rpi5-display arm64 1 5.1.0 0.6.1 0.11.1 base=rpi-image-gen base_version=v2.9.0
assert_eq "it carries what is inside and the base, in that order" \
  "$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); d.pop("built_at"); print(json.dumps(d))' "$WORK/m.json")" \
  '{"target": "rpi5-display", "architecture": "arm64", "display": true, "core_version": "5.1.0", "supervisor_version": "0.6.1", "renderer_version": "0.11.1", "base": "rpi-image-gen", "base_version": "v2.9.0"}'
assert_contains "and when it was built" "$(cat "$WORK/m.json")" '"built_at": '

echo "  -- a certificate authority for the build alone"
mkdir -p "$ROOTFS/usr/sbin"
printf '#!/bin/sh\n' > "$ROOTFS/usr/sbin/update-ca-certificates"
chmod 755 "$ROOTFS/usr/sbin/update-ca-certificates"
echo 'the proxy' > "$WORK/proxy.crt"
RAN=""
in_chroot() { RAN="$*"; }
trust_build_authority
[ -z "$RAN" ] && [ ! -e "$ROOTFS$BUILD_AUTHORITY" ] || fail "a build given no authority trusts one"
IMAGE_BUILD_CA="$WORK/proxy.crt" trust_build_authority
assert_eq "the build has it" "$(cat "$ROOTFS$BUILD_AUTHORITY")" "the proxy"
assert_eq "and trusts it" "$RAN" "update-ca-certificates"
forget_build_authority
[ ! -e "$ROOTFS$BUILD_AUTHORITY" ] || fail "the image keeps the build's authority"
assert_eq "and no longer trusts it" "$RAN" "update-ca-certificates --fresh"
# shellcheck source=/dev/null
. "$PKG_DIR/lib/common.sh"

echo "  -- a resolv.conf that is a file"
mkdir -p "$ROOTFS/etc"
printf 'nameserver 192.0.2.53\n' > "$ROOTFS/etc/resolv.conf"
use_build_dns
assert_eq "the build resolves as the host does" \
  "$(cat "$ROOTFS/etc/resolv.conf")" "$(cat /etc/resolv.conf)"
restore_dns
assert_eq "the image gets its own file back" "$(cat "$ROOTFS/etc/resolv.conf")" "nameserver 192.0.2.53"

echo "  -- a resolv.conf that is a symlink"
rm -f "$ROOTFS/etc/resolv.conf"
ln -s ../run/systemd/resolve/stub-resolv.conf "$ROOTFS/etc/resolv.conf"
use_build_dns
[ -L "$ROOTFS/etc/resolv.conf" ] && fail "the build writes through the link into the image's /run"
restore_dns
assert_eq "the link comes back pointing where it did" \
  "$(readlink "$ROOTFS/etc/resolv.conf")" "../run/systemd/resolve/stub-resolv.conf"

echo "  -- no resolv.conf at all"
rm -f "$ROOTFS/etc/resolv.conf"
use_build_dns
restore_dns
assert_no_file "none is left behind" "$ROOTFS/etc/resolv.conf"

echo "  -- the overlay's ownership"
if [ "$(id -u)" -eq 0 ]; then
  SCRIPT_DIR="$WORK/pkg"
  mkdir -p "$SCRIPT_DIR/overlays/test/etc/issue.d" "$WORK/image/etc"
  echo notice > "$SCRIPT_DIR/overlays/test/etc/issue.d/10-test.issue"
  chown -R 1001:1001 "$SCRIPT_DIR/overlays/test"
  ROOTFS="$WORK/image"
  install_overlay test
  assert_eq "the image root stays root's" "$(stat -c %U "$ROOTFS")" root
  assert_eq "and so does /etc" "$(stat -c %U "$ROOTFS/etc")" root
  assert_eq "and the files it brings" "$(stat -c %U:%G "$ROOTFS/etc/issue.d/10-test.issue")" root:root
  ROOTFS="$WORK/rootfs"
else
  echo "    SKIP: ownership needs root"
fi

echo "  -- the overlay's modes"
SCRIPT_DIR="$WORK/modes"
mkdir -p "$SCRIPT_DIR/overlays/test/etc/new" "$WORK/moded/etc"
printf '#!/bin/sh\n' > "$SCRIPT_DIR/overlays/test/etc/new/hook.sh"
chmod 775 "$SCRIPT_DIR/overlays/test" "$SCRIPT_DIR/overlays/test/etc"
chmod 755 "$SCRIPT_DIR/overlays/test/etc/new/hook.sh" "$WORK/moded" "$WORK/moded/etc"
ROOTFS="$WORK/moded"
install_overlay test
assert_mode "a group-writable checkout leaves the image root as it was" "$ROOTFS" 755
assert_mode "and /etc" "$ROOTFS/etc" 755
[ -x "$ROOTFS/etc/new/hook.sh" ] || fail "a script loses its execute bit"
ROOTFS="$WORK/rootfs"

echo "  -- enabled units, whose links are absolute"
ROOTFS="$WORK/units"
mkdir -p "$ROOTFS/etc/systemd/system/multi-user.target.wants"
ln -s /etc/systemd/system/kalinka-test-absent.service \
  "$ROOTFS/etc/systemd/system/multi-user.target.wants/kalinka-test-absent.service"
( require_enabled multi-user.target kalinka-test-absent.service ) 2>/dev/null \
  || fail "missed an enabled unit whose link does not resolve on the build host"
( require_disabled multi-user.target kalinka-test-absent.service ) 2>/dev/null \
  && fail "took a unit whose link does not resolve on the build host for disabled"
( require_disabled multi-user.target never-enabled.service ) \
  || fail "refused a unit that is not enabled"
ROOTFS="$WORK/rootfs"

echo "  -- server image services follow the installed bundle"
(
  ROOTFS="$WORK/units"
  wants="$ROOTFS/etc/systemd/system/multi-user.target.wants"
  mkdir -p "$ROOTFS/opt/kalinka/venv/bin"
  touch "$ROOTFS/opt/kalinka/venv/bin/kalinka-server"
  chmod 755 "$ROOTFS/opt/kalinka/venv/bin/kalinka-server"
  in_chroot() {
    case "$1" in
      fpcalc) echo "FINGERPRINT=fixture" ;;
      dpkg-query) dpkg-query --admindir="$WORK" "${@:2}" ;;
    esac
  }
  cat > "$WORK/status" <<'EOF'
Package: kalinka-server
Status: install ok installed
Architecture: all
Version: 5.27.0
Maintainer: Fixture <fixture@example.org>
Depends: python3
Recommends: kalinka-web
Description: Image test
EOF
  ln -s /etc/systemd/system/kalinka.service "$wants/kalinka.service"
  ( verify_kalinka ) >/dev/null 2>&1 && exit 1
  ln -s /usr/lib/systemd/system/kalinka-renderer.service "$wants/kalinka-renderer.service"
  verify_kalinka >/dev/null || exit 1

  sed -i 's/^Recommends:.*/Recommends: kalinka-web, kalinka-transcoder/' "$WORK/status"
  ( verify_kalinka ) >/dev/null 2>&1 && exit 1
  ln -s /usr/lib/systemd/system/kalinka-transcoder.service "$wants/kalinka-transcoder.service"
  verify_kalinka >/dev/null
) || fail "require the transcoder only for server bundles that declare it"

echo "  -- no compiler came in"
ROOTFS="$WORK/clean"
mkdir -p "$ROOTFS/usr/bin" "$ROOTFS/usr/lib/x86_64-linux-gnu"
touch "$ROOTFS/usr/bin/python3.13" "$ROOTFS/usr/lib/x86_64-linux-gnu/libgcc_s.so.1"
( require_no_compiler ) 2>/dev/null || fail "refused an image with no compiler"
for found in usr/bin/gcc-14 usr/bin/aarch64-linux-gnu-gcc-14 usr/include/python3.13/Python.h; do
  ROOTFS="$WORK/with-${found##*/}"
  mkdir -p "$ROOTFS/${found%/*}"
  touch "$ROOTFS/$found"
  message="$(require_no_compiler 2>&1)" && fail "took an image with /$found"
  assert_contains "and names /$found" "$message" "/$found came in"
done
ROOTFS="$WORK/rootfs"

echo "  -- the sealed root carries no server id"
ROOTFS="$WORK/sealed"
mkdir -p "$ROOTFS/var/lib/kalinka" "$ROOTFS/var/cache/kalinka/pip" "$ROOTFS/var/log"
echo 0b0c5a3e-8c1b-4a51-9a0d-6c9b1c7f1e2a > "$ROOTFS/var/lib/kalinka/server_id"
echo '{}' > "$ROOTFS/var/lib/kalinka/last_install.json"
( in_chroot() { :; }; seal_rootfs ) >/dev/null
assert_no_file "the box flashed from it makes its own" "$ROOTFS/var/lib/kalinka/server_id"
assert_no_file "and starts without the build's pip cache" "$ROOTFS/var/cache/kalinka"
assert_file "but keeps what bootstrap recorded of the venv" "$ROOTFS/var/lib/kalinka/last_install.json"
mkdir -p "$ROOTFS/var/lib/kalinka/private"
touch "$ROOTFS/var/lib/kalinka/private/config.key"
if ( seal_kalinka ) >/dev/null 2>&1; then
  fail "refuse to distribute an image with a shared configuration key"
fi

# rpi-image-gen's root is never given to seal_rootfs, whose restore_dns would take its resolv.conf.
hook="$(cat "$PKG_DIR/rpi-image-gen/kalinka-hook.sh")"
# After the last install, or a later one would put an id back.
[[ "$hook" == *$'\ninstall_supervisor\n'*$'\nseal_kalinka'* ]] \
  || fail "the Pi images keep the server id the build's install made"
build="$(cat "$PKG_DIR/build-image.sh")"
[[ "$build" == *$'\ninstall_supervisor\n'*$'\nseal_rootfs\n'* ]] \
  || fail "the PC image keeps the server id the build's install made"
ROOTFS="$WORK/rootfs"

exit "$FAILURES"
