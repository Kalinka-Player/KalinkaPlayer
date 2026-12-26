# shellcheck shell=bash

stage_test_packages() {
  local source="$1" destination="$2" architecture="$3" file package version arch filename
  local supervisor="${4:-}"
  local -A seen=()
  [ -d "$source" ] || die "TEST_DEBS_DIR is not a directory: $source"
  local -a files=("$source"/*.deb)
  if [ -n "$supervisor" ]; then
    [ -f "$supervisor" ] || die 'SUPERVISOR_DEB does not exist'
    [ "$(dpkg-deb -f "$supervisor" Package)" = kalinka-supervisor ] || die 'wrong supervisor package'
    # Stage the explicit selection first; omit bundled supervisor versions so
    # apt and the verification manifest agree on the package being installed.
    files=("$supervisor" "${files[@]}")
  fi
  mkdir -p "$destination"
  : > "$destination/packages.tsv"
  for file in "${files[@]}"; do
    [ -f "$file" ] || continue
    package="$(dpkg-deb -f "$file" Package)"
    if [ "$package" = kalinka-supervisor ] && [ -n "$supervisor" ] && [ -n "${seen[$package]:-}" ]; then
      continue
    fi
    version="$(dpkg-deb -f "$file" Version)"
    arch="$(dpkg-deb -f "$file" Architecture)"
    case "$package" in kalinka-*) ;; *) die "not a Kalinka test package: $package" ;; esac
    [ "$arch" = all ] || [ "$arch" = "$architecture" ] || die "wrong architecture for $package: $arch"
    [ -z "${seen[$package]:-}" ] || die "more than one test package for $package"
    seen[$package]=1
    filename="$(basename "$file")"
    cp "$file" "$destination/$filename"
    printf '%s\t%s\t%s\t%s\t%s\n' "$package" "$version" "$arch" "$filename" \
      "$(sha256sum "$destination/$filename" | cut -d ' ' -f1)" >> "$destination/packages.tsv"
  done
  for package in kalinka-server kalinka-plugin-sdk kalinka-plugin-bluetooth; do
    [ -n "${seen[$package]:-}" ] || die "missing test package: $package"
  done
}

# The supervisor among the staged packages, or nothing.
staged_supervisor() {
  awk -F '\t' -v dir="$1" '$1 == "kalinka-supervisor" { print dir "/" $4 }' "$1/packages.tsv"
}

configure_test_inputs() {
  local root="$1" manifest="$2"
  mkdir -p "$root/etc/kalinka"
  python3 - "$root/etc/kalinka/kalinka_conf.cfg" "$manifest" <<'PY'
import json, pathlib, sys
path, manifest = map(pathlib.Path, sys.argv[1:])
data = json.loads(path.read_text()) if path.exists() else {}
packages = {line.split('\t')[0] for line in manifest.read_text().splitlines()}
data['base_config.server.auto_upgrade'] = False
for plugin in ('bluetooth', 'airplay'):
    if f'kalinka-plugin-{plugin}' in packages:
        data[f'input_modules.{plugin}.enabled'] = True
path.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n')
PY
  chmod 600 "$root/etc/kalinka/kalinka_conf.cfg"
}

# Usage: install_test_packages DIR   as stage_test_packages left it; empty for a release image.
install_test_packages() {
  local source="$1" file
  [ -n "$source" ] || return 0
  log "Installing the test packages over the release"
  mkdir -p "$ROOTFS/tmp/kalinka-test-debs"
  local -a packages=()
  for file in "$source"/*.deb; do
    cp "$file" "$ROOTFS/tmp/kalinka-test-debs/"
    packages+=("/tmp/kalinka-test-debs/$(basename "$file")")
  done
  in_chroot apt-get install -y --no-install-recommends --allow-downgrades "${packages[@]}"
  install -D -m 644 "$source/packages.tsv" "$ROOTFS/usr/share/kalinka/test-packages.tsv"
  configure_test_inputs "$ROOTFS" "$source/packages.tsv"
  in_chroot chown kalusr:kalusr /etc/kalinka/kalinka_conf.cfg
  rm -rf "$ROOTFS/tmp/kalinka-test-debs"
}

verify_test_packages() {
  local source="$1" package version _metadata actual
  [ -n "$source" ] || return 0
  while IFS=$'\t' read -r package version _metadata; do
    # shellcheck disable=SC2016
    actual="$(in_chroot dpkg-query -W -f='${Version}' "$package")"
    [ "$actual" = "$version" ] || die "$package is $actual, expected $version"
  done < "$source/packages.tsv"
  in_chroot /opt/kalinka/venv/bin/python -c \
    'from kalinka_plugin_sdk import LivePolicy; from kalinka_plugin_bluetooth import KalinkaPluginBluetooth'
  if grep -q '^kalinka-plugin-airplay[[:space:]]' "$source/packages.tsv"; then
    in_chroot /opt/kalinka/venv/bin/python -c 'import kalinka_plugin_airplay'
    in_chroot /usr/libexec/kalinka-plugin-airplay/shairport-sync -V
  fi
  in_chroot /usr/bin/kalinka-renderer --help >/dev/null
  in_chroot /opt/kalinka/venv/bin/pip check
  require_disabled bluetooth.target bluealsa.service bluealsa-aplay.service
  [ -f "$ROOTFS/usr/lib/systemd/system/kalinka.service.d/kalinka-plugin-bluetooth.conf" ] \
    || die 'the Bluetooth receiver does not start with Kalinka'
  [ -f "$ROOTFS/usr/share/kalinka-web/index.html" ] || die 'the test image has no browser UI'
  [ "$(in_chroot stat -c '%U %a' /etc/kalinka/kalinka_conf.cfg)" = 'kalusr 600' ] \
    || die 'the server cannot read its test settings'
}
