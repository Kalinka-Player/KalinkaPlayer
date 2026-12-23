#!/usr/bin/env bash
set -euo pipefail
pkg_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
arch="${GOARCH:-$(dpkg --print-architecture)}"
case "$arch" in amd64|arm64) ;; *) echo 'Supported package architectures: amd64, arm64' >&2; exit 1;; esac
. "$pkg_dir/../../scripts/tag_version.sh"
version="${VERSION:-$(tag_version kalinka-supervisor-v)}"
out_dir="${OUT_DIR:-$pkg_dir/build}"
dpkg --validate-version "$version"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
chmod 755 "$stage"
mkdir -p "$stage/DEBIAN" "$stage/usr/lib/kalinka-supervisor" "$stage/usr/lib/systemd/system" "$stage/usr/lib/NetworkManager/conf.d" "$out_dir"
GOARCH="$arch" VERSION="$version" "$pkg_dir/build.sh" "$stage/usr/lib/kalinka-supervisor/kalinka-supervisor"
install -Dm 644 "$pkg_dir/debian/copyright" "$stage/usr/share/doc/kalinka-supervisor/copyright"
install -m 644 "$pkg_dir/internal/control/web/fonts/"OFL-*.txt "$stage/usr/share/doc/kalinka-supervisor/"
install -m 755 "$pkg_dir/reinstall.sh" "$pkg_dir/soundcard.sh" "$pkg_dir/remove-plugin.sh" "$pkg_dir/os-update.sh" "$pkg_dir/os-cleanup.sh" "$stage/usr/lib/kalinka-supervisor/"
install -m 644 "$pkg_dir/dietpi-conf.sh" "$pkg_dir/boot-config.sh" "$stage/usr/lib/kalinka-supervisor/"
install -m 644 "$pkg_dir/systemd/"* "$stage/usr/lib/systemd/system/"
install -m 644 "$pkg_dir/networkmanager/kalinka-wifi-powersave.conf" "$stage/usr/lib/NetworkManager/conf.d/"
cat > "$stage/DEBIAN/control" <<CONTROL
Package: kalinka-supervisor
Version: $version
Architecture: $arch
Maintainer: Dmitry Savin <envelsavinds@gmail.com>
Depends: apt (>= 2.2), bluez, dbus, systemd, curl, network-manager | ifupdown, wpasupplicant, hostapd, dnsmasq-base, iw, rfkill, iproute2
Description: Independent Kalinka supervisor, nearby streamer setup and LAN control page
 Static Go service for Bluetooth and Wi-Fi hotspot provisioning with NetworkManager or DietPi networking,
 and a recovery page on the local network: status, restart, reboot, power off,
 OS updates, reinstall, plugin removal and, on a Raspberry Pi, choosing the sound card.
CONTROL
cat > "$stage/DEBIAN/postinst" <<'HOOK'
#!/bin/sh
set -e
if [ "$1" = configure ] && [ -d /run/systemd/system ]; then
  # Replacing the experimental Python service must not leave two BLE owners.
  systemctl disable --now kalinka-provision.service 2>/dev/null || true
  systemctl daemon-reload
  # Older packages also linked the unit into radio targets; reenable drops those links.
  systemctl reenable kalinka-supervisor.service || true
  # dietpi.txt names a sound card only where DietPi's own tool can apply it, and only a Pi loads one.
  if [ -x /boot/dietpi/func/dietpi-set_hardware ] && [ -f /boot/firmware/config.txt ]; then
    systemctl enable kalinka-soundcard.service || true
  fi
  # The image's unit stayed active after its run, which the supervisor reads as busy until a restart.
  if [ "$(systemctl show --property=SubState --value kalinka-soundcard.service 2>/dev/null)" = exited ]; then
    systemctl stop kalinka-soundcard.service || true
  fi
  # Saved Wi-Fi profiles follow the package's power-saving default when next activated; the running one follows now.
  if systemctl is-active --quiet NetworkManager.service; then
    systemctl reload NetworkManager.service || true
    if [ ! -e /etc/NetworkManager/conf.d/kalinka-wifi-powersave.conf ]; then
      for phy in /sys/class/net/*/phy80211; do
        [ -e "$phy" ] || continue
        iface="${phy%/phy80211}"
        iw dev "${iface##*/}" set power_save off || true
      done
    fi
  fi
  # Core's upgrade installs this package under set -e: a start failure must not abort it.
  systemctl --no-block restart kalinka-supervisor.service || true
fi
HOOK
cat > "$stage/DEBIAN/prerm" <<'HOOK'
#!/bin/sh
set -e
if [ "$1" = remove ] && [ -d /run/systemd/system ]; then
  systemctl disable --now kalinka-supervisor.service
  systemctl disable kalinka-soundcard.service || true
fi
HOOK
cat > "$stage/DEBIAN/postrm" <<'HOOK'
#!/bin/sh
set -e
if [ -d /run/systemd/system ]; then systemctl daemon-reload; fi
HOOK
chmod 755 "$stage/DEBIAN/"postinst "$stage/DEBIAN/"prerm "$stage/DEBIAN/"postrm
dpkg-deb --root-owner-group --build "$stage" "$out_dir/kalinka-supervisor_${version}_${arch}.deb"
