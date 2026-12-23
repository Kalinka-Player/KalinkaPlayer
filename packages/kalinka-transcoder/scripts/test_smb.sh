#!/usr/bin/env bash
# Run the SMB tests against a Samba server in rootless podman, on the image the
# system tests use. Usage: scripts/test_smb.sh <kalinka-transcoder-tests>
set -euo pipefail

tests="$(realpath "$1")"
image=localhost/kalinka-system-test-smb:latest
context="$(cd "$(dirname "$0")/../../../tests/system/smb" && pwd)"
music="$(mktemp -d)"
container=

cleanup() {
  [ -z "$container" ] || podman rm -f "$container" >/dev/null
  rm -r -- "$music"
}
trap cleanup EXIT

podman image exists "$image" || podman build -q -t "$image" "$context"
container="$(podman run -d -p 127.0.0.1::445 -v "$music:/music:Z" \
  -v "$context/smb.conf:/etc/samba/smb.conf:ro,Z" "$image")"
port="$(podman port "$container" 445/tcp)"
port="${port##*:}"
for _ in $(seq 100); do
  # Inside: podman accepts on the published port before anything listens.
  if podman exec "$container" bash -c 'exec 3<>/dev/tcp/127.0.0.1/445' \
    2>/dev/null; then break; fi
  sleep 0.1
done

KALINKA_SMB_TEST_SERVER="127.0.0.1:$port" KALINKA_SMB_TEST_DIR="$music" \
  "$tests" --gtest_filter='SmbShare.*'
