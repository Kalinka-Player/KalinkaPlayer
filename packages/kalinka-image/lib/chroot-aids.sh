# shellcheck shell=bash
# What the chroot needs while packages go in, taken out again before sealing. Defines only.

BUILD_AUTHORITY=/usr/local/share/ca-certificates/kalinka-image-build.crt

start_build_aids() {
  # fpcalc's recommends reach Mesa and LLVM, and by-source upgrades would move the kernel with linux-libc-dev.
  printf 'APT::Install-Recommends "false";\nAPT::Get::Upgrade-By-Source-Package "false";\n' \
    > "$ROOTFS/etc/apt/apt.conf.d/99kalinka-image-build"

  # No systemd runs in a chroot; build-aids/systemctl says what stands in for it.
  [ ! -e "$ROOTFS/usr/sbin/policy-rc.d" ] || die "the base system already has a policy-rc.d"
  printf '#!/bin/sh\nexit 101\n' > "$ROOTFS/usr/sbin/policy-rc.d"
  chmod 755 "$ROOTFS/usr/sbin/policy-rc.d"
  in_chroot dpkg-divert --local --rename --divert /usr/bin/systemctl.real \
    --add /usr/bin/systemctl
  install -m 755 "$SCRIPT_DIR/build-aids/systemctl" "$ROOTFS/usr/bin/systemctl"
  trust_build_authority
}

stop_build_aids() {
  forget_build_authority
  rm -f "$ROOTFS/usr/bin/systemctl"
  in_chroot dpkg-divert --local --rename --divert /usr/bin/systemctl.real \
    --remove /usr/bin/systemctl
  rm -f "$ROOTFS/usr/sbin/policy-rc.d"
  # The build's apt settings do not bind the machine's owner.
  rm -f "$ROOTFS/etc/apt/apt.conf.d/99kalinka-image-build"
}

# For a build whose downloads another authority signs for, such as a proxy's.
trust_build_authority() {
  [ -n "${IMAGE_BUILD_CA:-}" ] || return 0
  install -D -m 644 "$IMAGE_BUILD_CA" "$ROOTFS$BUILD_AUTHORITY"
  # A ca-certificates installed later takes it in by itself.
  [ ! -x "$ROOTFS/usr/sbin/update-ca-certificates" ] || in_chroot update-ca-certificates
}

forget_build_authority() {
  [ -e "$ROOTFS$BUILD_AUTHORITY" ] || return 0
  rm -f "$ROOTFS$BUILD_AUTHORITY"
  in_chroot update-ca-certificates --fresh
}

# mmdebstrap holds a policy-rc.d of its own until it finishes, and removes it then.
hold_mmdebstrap_policy() {
  mv "$ROOTFS/usr/sbin/policy-rc.d" "$WORK/policy-rc.d.mmdebstrap"
}

restore_mmdebstrap_policy() {
  [ ! -e "$WORK/policy-rc.d.mmdebstrap" ] \
    || mv -f "$WORK/policy-rc.d.mmdebstrap" "$ROOTFS/usr/sbin/policy-rc.d"
}

# The image's own resolv.conf, file or symlink, comes back exactly as it was.
use_build_dns() {
  local conf="$ROOTFS/etc/resolv.conf" saved="$WORK/resolv.conf.image"
  rm -f "$saved"
  if [ -e "$conf" ] || [ -L "$conf" ]; then
    cp -a "$conf" "$saved"
    rm -f "$conf"
  fi
  # The chroot shares the host's network, where public resolvers may be blocked but its own works.
  cat /etc/resolv.conf > "$conf"
}

restore_dns() {
  local conf="$ROOTFS/etc/resolv.conf" saved="$WORK/resolv.conf.image"
  rm -f "$conf"
  if [ -e "$saved" ] || [ -L "$saved" ]; then
    cp -a "$saved" "$conf"
  fi
}
