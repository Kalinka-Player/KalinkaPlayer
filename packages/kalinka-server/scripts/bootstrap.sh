#!/usr/bin/env bash
set -euo pipefail

# The roots are overridable only so the wheel-install policy below can be
# exercised in tests; the unit sets none of them.
INSTALL_DIR="${KALINKA_INSTALL_DIR:-/opt/kalinka}"
VENV_DIR="$INSTALL_DIR/venv"
WHEELS_DIR="$INSTALL_DIR/wheels"
MANIFESTS_DIR="$INSTALL_DIR/allowed_packages"
CACHE_DIR="${KALINKA_CACHE_DIR:-/var/cache/kalinka}"
STATE_DIR="${KALINKA_STATE_DIR:-/var/lib/kalinka}"
PENDING_INSTALLS="$STATE_DIR/pending_installs.json"
LAST_INSTALL="$STATE_DIR/last_install.json"

# Under systemd hardening (`ProtectHome=yes`), pip should not rely on $HOME/.cache.
# Use the service cache directory so wheel installs keep cache enabled.
export XDG_CACHE_HOME="$CACHE_DIR"
export PIP_CACHE_DIR="$CACHE_DIR/pip"
mkdir -p "$PIP_CACHE_DIR"
chmod 755 "$CACHE_DIR" "$PIP_CACHE_DIR" || true
# numba's cache dir is set via Environment= in kalinka.service — it
# isn't pre-created here because mkdir under ExecStartPre runs as root
# and would leave the dir root-owned. numba creates it on first JIT
# compile as kalusr (who already owns /var/cache/kalinka thanks to
# CacheDirectory=kalinka in the unit).

# Include piwheels' 32-bit ARM wheels alongside PyPI's wheels. pip considers
# both indexes and selects a compatible release; index order is not priority.
# All installs below require wheels, including dependencies of bundled wheels,
# so an unavailable wheel fails instead of compiling during service startup.
# Override either URL via the systemd unit's Environment= directive if needed.
export PIP_INDEX_URL="${PIP_INDEX_URL:-https://www.piwheels.org/simple}"
export PIP_EXTRA_INDEX_URL="${PIP_EXTRA_INDEX_URL:-https://pypi.org/simple}"

# Create venv if it doesn't exist
if [ ! -d "$VENV_DIR" ]; then
  echo "[bootstrap] Creating Python venv at $VENV_DIR"
  python3 -m venv "$VENV_DIR"
  chown -R root:root "$VENV_DIR"
  chmod -R go-w "$VENV_DIR"
fi

# Install all wheels found in the wheels directory
shopt -s nullglob
wheels=( "$WHEELS_DIR"/*.whl )
constraints="$INSTALL_DIR/constraints.txt"
if [ ${#wheels[@]} -gt 0 ] && [ ! -r "$constraints" ]; then
  echo "[bootstrap] Missing runtime constraints: $constraints" >&2
  exit 1
fi
requirements=( "${wheels[@]}" )
# Only the newest wheel of each package. A hand-copied wheel outlives the deb
# upgrade beside it; pip refuses the pair, and the singly fallback would then
# leave whichever came last in glob order installed: 5.9.1+local over 5.10.0.
# On any failure here every wheel is kept, as before.
if [ ${#wheels[@]} -gt 0 ] && selected=$("$VENV_DIR/bin/python" - "$constraints" "${wheels[@]}" <<'PY'
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

try:
    from packaging.requirements import Requirement
    from packaging.utils import parse_wheel_filename
except ImportError:
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import parse_wheel_filename

constraints, *wheels = sys.argv[1:]
best = {}
for path in wheels:
    try:
        name, release, *_ = parse_wheel_filename(Path(path).name)
    except Exception:
        name, release = path, None
    if name not in best or (release is not None and release > best[name][0]):
        best[name] = (release, path)
kept = {path for _, path in best.values()}
for path in wheels:
    if path in kept:
        print(path)
    else:
        print(f"[bootstrap] ignoring older {Path(path).name}", file=sys.stderr)

# pip only applies constraints to packages it resolves. Include previously
# enabled features that drifted, without installing any unused features.
for line in Path(constraints).read_text().splitlines():
    if not line.strip() or line.startswith("#"):
        continue
    req = Requirement(line)
    if req.marker and not req.marker.evaluate():
        continue
    try:
        installed = version(req.name)
    except PackageNotFoundError:
        continue
    if installed not in req.specifier:
        print(req.name)
PY
); then
  mapfile -t requirements <<<"$selected"
fi
if [ ${#wheels[@]} -gt 0 ]; then
  echo "[bootstrap] Installing wheels: ${requirements[*]}"
  if ! "$VENV_DIR/bin/pip" install --quiet --upgrade --no-input \
      --only-binary=:all: --constraint "$constraints" "${requirements[@]}"; then
    # One wheel pip cannot place must not cost the server its startup. A plugin
    # from outside the bundle is left behind by an SDK major — its pin excludes
    # the SDK now shipping, and resolving the whole directory at once turns that
    # into a server that never boots. Installed one at a time, the bundle still
    # lands, pip refuses only the odd one out, and the server's REQUIRES_SDK
    # check keeps any copy of it an earlier boot installed from being set up.
    echo "[bootstrap] Wheels do not resolve together; installing them singly" >&2
    ordered=()
    # The SDK leads: everything else requires it, and no index carries it, so a
    # plugin installed ahead of it has nowhere to resolve it from.
    for wheel in "${requirements[@]}"; do
      case "${wheel##*/}" in kalinka_plugin_sdk-*) ordered+=( "$wheel" ) ;; esac
    done
    for wheel in "${requirements[@]}"; do
      case "${wheel##*/}" in kalinka_plugin_sdk-*) ;; *) ordered+=( "$wheel" ) ;; esac
    done
    for wheel in "${ordered[@]}"; do
      "$VENV_DIR/bin/pip" install --quiet --upgrade --no-input \
        --only-binary=:all: --constraint "$constraints" "$wheel" \
        || echo "[bootstrap] skipped ${wheel##*/}" >&2
    done
  fi
else
  echo "[bootstrap] No wheels found in $WHEELS_DIR"
fi

# Apply any pending optional-package install requests. The helper reads
# the kalusr-written request file, intersects it with deb-shipped
# manifests in $MANIFESTS_DIR (root-owned, immutable to kalusr), and
# pip-installs the resolved specs. Failures don't block server startup —
# the helper writes results to $LAST_INSTALL and moves the request file
# aside so the same request isn't retried on every boot.
if [ -f "$PENDING_INSTALLS" ]; then
  echo "[bootstrap] Found pending installs at $PENDING_INSTALLS"
  "$VENV_DIR/bin/python" -m kalinka_server.install_pending \
    "$PENDING_INSTALLS" "$MANIFESTS_DIR" "$LAST_INSTALL" \
    || echo "[bootstrap] install_pending exited non-zero; continuing"
fi
