#!/usr/bin/env bash
# Run the SMB tests against a Samba server in rootless podman, on the image the
# system tests use. Usage: scripts/test_smb.sh <kalinka-transcoder-tests>
set -euo pipefail

tests="$(realpath "$1")"
image=localhost/kalinka-system-test-smb:latest
context="$(cd "$(dirname "$0")/../../../tests/system/smb" && pwd)"
work="$(mktemp -d)"
mkdir "$work/music"
container=

stop() {
  [ -z "$container" ] || podman rm -f "$container" >/dev/null
  container=
}
cleanup() {
  stop
  rm -r -- "$work"
}
trap cleanup EXIT

run_against() { # <smb.conf> [tests to leave out]
  local port
  container="$(podman run -d -p 127.0.0.1::445 -v "$work/music:/music:Z" \
    -v "$1:/etc/samba/smb.conf:ro,Z" "$image")"
  port="$(podman port "$container" 445/tcp)"
  port="${port##*:}"
  for _ in $(seq 100); do
    # Inside: podman accepts on the published port before anything listens.
    if podman exec "$container" bash -c 'exec 3<>/dev/tcp/127.0.0.1/445' \
      2>/dev/null; then break; fi
    sleep 0.1
  done
  KALINKA_SMB_TEST_SERVER="127.0.0.1:$port" KALINKA_SMB_TEST_DIR="$work/music" \
    "$tests" --gtest_filter='SmbShare.*:StreamServerTest.ContinuousAlbumOnNativeMusicReader:SmbPassthroughTest.*'"${2:+-$2}"
  stop
}

podman image exists "$image" || podman build -q -t "$image" "$context"
run_against "$context/smb.conf"
echo "Again, with a server that answers only two requests at once"
sed '/^\[global\]/a smb2 max credits = 2' "$context/smb.conf" >"$work/smb.conf"
run_against "$work/smb.conf" SmbShare.KeepsUpWithDsd512OverASlowLink
