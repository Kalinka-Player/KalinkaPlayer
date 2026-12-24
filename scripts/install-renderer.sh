#!/usr/bin/env bash
#
# install-renderer.sh — install a published Kalinka renderer release from GitHub.
#
# The renderer has its own release train (`kalinka-renderer-v*` tags),
# separate from the `kalinka-v*` app bundle: a playback box may run only the
# renderer, a server box may run no renderer at all. This script installs the
# package matching THIS machine — the .deb on Debian/Ubuntu, the .rpm on
# Fedora — for its architecture, and the package's systemd unit starts the
# renderer immediately and on every boot. Where no native package fits, as on
# Ubuntu before 26.04, Debian before 13 or a system with neither dpkg nor rpm,
# it names the release's Flatpak bundle for the machine, if any, and exits 69.
#
# Usage:
#   ./install-renderer.sh                          # latest renderer release
#   ./install-renderer.sh 0.1.0                    # specific version
#   ./install-renderer.sh kalinka-renderer-v0.1.0  # same, full tag form
#
# Env:
#   KALINKA_REPO   owner/repo to pull the release from (default: Kalinka-Player/KalinkaPlayer)
#   GITHUB_TOKEN   optional, only to avoid the 60-req/hr anonymous API limit
#   KALINKA_REINSTALL  set to 1 to install the deb again when that version is already there
#   NO_APT_UPDATE  set to 1 never to run `apt-get update`, not even to retry a failed install
#   KALINKA_SUPERVISOR set to 1 to install the supervisor too, so the app can set
#                      up this box's sound card (64-bit Debian-based systems only)
#   KALINKA_SUPERVISOR_INSTALLER  URL of the supervisor installer to use instead of
#                      the one beside this script or on kalinkaplayer.com
#
# The download runs as your user; only the install step uses sudo. Running the
# whole script under sudo is fine too.
set -euo pipefail

REPO="${KALINKA_REPO:-Kalinka-Player/KalinkaPlayer}"
API="https://api.github.com/repos/${REPO}/releases"
FLATPAK_README="https://github.com/${REPO}/blob/main/packages/kalinka-renderer/flatpak/README.md"
REQUEST="${1:-}"   # optional version or tag

have() { command -v "$1" >/dev/null 2>&1; }

die() { echo "error: $*" >&2; exit 1; }

# --- detect package format, distro and architecture ---------------------------
ID="" VERSION_ID=""
[ -r /etc/os-release ] && . /etc/os-release
PLATFORM="${ID:-unknown}-${VERSION_ID:-unknown}"

if have dpkg; then
  FORMAT=deb
  ARCH="$(dpkg --print-architecture)"
  case "$ARCH" in
    arm64|amd64|armhf) ;;
    *) die "unsupported architecture: $ARCH (need arm64, amd64 or armhf)" ;;
  esac
elif have rpm; then
  FORMAT=rpm
  case "$(uname -m)" in
    aarch64) ARCH=aarch64 ;;
    x86_64)  ARCH=x86_64 ;;
    *) die "unsupported architecture: $(uname -m) (need aarch64 or x86_64)" ;;
  esac
else
  FORMAT=flatpak
  ARCH="$(uname -m)"
fi

# Older Ubuntu and Debian cannot load the libraries used by the native renderer.
# Debian testing and sid have no VERSION_ID, so they still try the deb.
if [ "$FORMAT" = deb ]; then
  case "$ID" in
    ubuntu) floor=26.04 ;;
    debian|raspbian) floor=13 ;;
    *) floor="" ;;
  esac
  if [ -n "$floor" ] && [ -n "$VERSION_ID" ] && dpkg --compare-versions "$VERSION_ID" lt "$floor"; then
    FORMAT=flatpak
  fi
fi

# A platform without a native renderer hands off below, before the supervisor.
if [ "${KALINKA_SUPERVISOR:-0}" = 1 ] && [ "$FORMAT" != flatpak ]; then
  [ "$FORMAT" = deb ] \
    || die "the supervisor is packaged for Debian-based systems only; leave KALINKA_SUPERVISOR unset"
  [ "$ARCH" != armhf ] \
    || die "the supervisor has no package for 32-bit ARM; leave KALINKA_SUPERVISOR unset"
fi

have python3 || die "python3 is required to parse the release metadata"

fetch() {  # fetch <url> -> stdout
  local url="$1" auth=()
  if [[ "$url" == https://api.github.com/* && -n "${GITHUB_TOKEN:-}" ]]; then
    auth=(-H "Authorization: Bearer $GITHUB_TOKEN")
  fi
  if have curl; then curl -q -fsSL "${auth[@]}" "$url"
  elif have wget; then wget -qO- "$url"
  else die "need 'curl' or 'wget' to download"; fi
}

download() {  # download <url> <dest>
  local url="$1" dest="$2"
  if have curl; then curl -q -fSL -o "$dest" "$url"
  else wget -O "$dest" "$url"; fi
}

# No retry brings a native renderer to a platform without one, so hand off anyway.
release_unreadable() {  # release_unreadable <why>
  [ "$FORMAT" = flatpak ] || die "$1"
  echo "error: $1" >&2
  echo ">> There is no native renderer for $PLATFORM ($ARCH)." >&2
  echo "   The renderer Flatpak, for releases that include one: $FLATPAK_README" >&2
  echo "   Or use the browser player or a renderer on another machine." >&2
  [ "${KALINKA_SUPERVISOR:-0}" != 1 ] || echo "   The supervisor was not installed either." >&2
  exit 69
}

# --- resolve the release ------------------------------------------------------
TAG=""
if [ -n "$REQUEST" ]; then
  case "$REQUEST" in
    kalinka-renderer-v*) TAG="$REQUEST" ;;
    v*)                  TAG="kalinka-renderer-$REQUEST" ;;
    *)                   TAG="kalinka-renderer-v$REQUEST" ;;
  esac
  echo ">> Looking up release $TAG in $REPO ..."
  json="$(fetch "$API/tags/$TAG")" || release_unreadable "release '$TAG' not found in $REPO"
else
  echo ">> Looking up the latest kalinka-renderer-v* release in $REPO ..."
  json="$(fetch "$API?per_page=30")" || release_unreadable "could not query releases for $REPO"
fi

# Prints the tag, native package URL, matching Flatpak URL, this machine's
# Flatpak arch, arches with bundles and the deb digest on separate lines. Debs are
# platform-specific (built against one distro's sonames): prefer the exact
# distro match, then another release of the same distro, then any deb of the
# right arch — apt's dependency check will refuse it if the sonames don't fit.
PARSER="$(mktemp --suffix=.py)"
TMPDIR_DL=""
cleanup() { rm -rf "$PARSER" ${TMPDIR_DL:+"$TMPDIR_DL"}; }
trap cleanup EXIT

cat > "$PARSER" <<'PY'
import sys, json, re
fmt, arch, platform, requested = sys.argv[1:5]
data = json.load(sys.stdin)
rel = None
if isinstance(data, list):
    for r in data:                     # newest first; skip drafts/prereleases
        if r.get("draft") or r.get("prerelease"):
            continue
        if str(r.get("tag_name", "")).startswith("kalinka-renderer-v"):
            rel = r
            break
elif isinstance(data, dict) and data.get("assets") is not None:
    rel = data
if not rel or rel.get("draft") or rel.get("prerelease"):
    sys.stderr.write("no kalinka-renderer-v* release found\n")
    sys.exit(1)
tag = rel["tag_name"]
if not re.fullmatch(r"kalinka-renderer-v\d+\.\d+\.\d+", tag) or (requested and tag != requested):
    sys.exit("unexpected renderer release tag")
assets = {a["name"]: a for a in rel.get("assets", [])}
if len(assets) != len(rel.get("assets", [])):
    sys.exit("duplicate renderer release asset")
names = {name: a["browser_download_url"] for name, a in assets.items()}
choice = None
digest = ""
if fmt == "deb":
    debs = sorted(n for n in names if n.endswith(f".{arch}.deb"))
    exact = [n for n in debs if n.endswith(f".{platform}.{arch}.deb")]
    family = [n for n in debs if f".{platform.split('-')[0]}-" in n]
    pick = next(iter(exact or family or debs), None)
    choice = names[pick] if pick else None
    if pick:
        if choice.rsplit("/", 1)[-1] != pick:
            sys.exit("renderer asset URL does not match its filename")
        digest = assets[pick].get("digest") or ""
    if pick and not exact:
        sys.stderr.write(
            f"note: this release has no deb built for {platform}; trying {pick},\n"
            "      which apt will refuse if its library versions differ.\n")
elif fmt == "rpm":
    choice = next((u for n, u in names.items()
                   if n.endswith(f".{arch}.rpm") and "debuginfo" not in n
                   and "debugsource" not in n), None)
bundle_arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(arch, arch)
covered = sorted(n[len("kalinka-renderer-"):-len(".flatpak")] for n in names
                 if n.startswith("kalinka-renderer-") and n.endswith(".flatpak"))
print(rel["tag_name"])
print(choice or "")
print(names.get(f"kalinka-renderer-{bundle_arch}.flatpak", ""))
print(bundle_arch)
print(" and ".join(covered))
print(digest)
PY
parsed="$(printf '%s' "$json" | python3 "$PARSER" "$FORMAT" "$ARCH" "$PLATFORM" "${TAG:-}")" \
  || release_unreadable "failed to pick a package from the release"

mapfile -t fields <<< "$parsed"
TAG="${fields[0]}" URL="${fields[1]:-}" BUNDLE_URL="${fields[2]:-}"
BUNDLE_ARCH="${fields[3]:-}" BUNDLES_FOR="${fields[4]:-}"

no_native_package() {
  echo ">> $TAG has no compatible native renderer for $PLATFORM ($ARCH)." >&2
  if [ -n "$BUNDLE_URL" ]; then
    echo "   Download the renderer Flatpak: $BUNDLE_URL" >&2
    echo "   Installation instructions: $FLATPAK_README" >&2
  else
    echo "   This release has no Flatpak for $BUNDLE_ARCH${BUNDLES_FOR:+, only for $BUNDLES_FOR}. Use the browser player or a renderer on another machine." >&2
  fi
  [ "${KALINKA_SUPERVISOR:-0}" != 1 ] || echo "   The supervisor was not installed either." >&2
  # EX_UNAVAILABLE lets install-release.sh continue without suggesting a retry.
  exit 69
}

[ -n "$URL" ] || no_native_package
SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  if have sudo; then SUDO="sudo"; else
    die "not root and 'sudo' not found — re-run as root or install sudo"
  fi
fi

NAME="${URL##*/}"

echo ">> Release: $TAG   package: $NAME"

TMPDIR_DL="$(mktemp -d)"
chmod 755 "$TMPDIR_DL"
download "$URL" "$TMPDIR_DL/$NAME"

# --- install ------------------------------------------------------------------
if [ "$FORMAT" = deb ]; then
  checksum="${fields[5]:-}"
  [[ "$checksum" =~ ^sha256:[a-f0-9]{64}$ ]] && \
    [ "$(sha256sum "$TMPDIR_DL/$NAME" | cut -d' ' -f1)" = "${checksum#sha256:}" ] \
    || die "checksum missing or incorrect for $NAME"
  version="$(dpkg-deb -f "$TMPDIR_DL/$NAME" Version)"
  [ "$(dpkg-deb -f "$TMPDIR_DL/$NAME" Package)" = kalinka-renderer ] && \
    [ "$(dpkg-deb -f "$TMPDIR_DL/$NAME" Architecture)" = "$ARCH" ] && \
    [ "$version" = "${TAG#kalinka-renderer-v}" ] || die "renderer package does not match $TAG for $ARCH"
  current="$(dpkg-query -W -f='${Version}' kalinka-renderer 2>/dev/null)" \
    || [ "$?" = 1 ] || die "cannot read the installed renderer version"
  [ -z "$current" ] || dpkg --compare-versions "$version" ge "$current" \
    || die "refusing to downgrade kalinka-renderer from $current to $version"
  APT_OPTS=(-o DPkg::Lock::Timeout=300 --no-remove)
  [ "${KALINKA_REINSTALL:-0}" != 1 ] || APT_OPTS+=(--reinstall)
  echo ">> Installing with apt ..."
  apt_install() {
    $SUDO apt-get "${APT_OPTS[@]}" install -y --no-install-recommends "$TMPDIR_DL/$NAME"
  }
  # The package lists can be stale or, as on the renderer image, absent, and a new dependency needs them.
  refresh_and_retry() {
    [ "${NO_APT_UPDATE:-0}" != 1 ] || return 1
    echo ">> Refreshing the package lists and trying again ..."
    $SUDO apt-get -o DPkg::Lock::Timeout=300 update && apt_install
  }
  if ! apt_install && ! refresh_and_retry; then
    # apt finishes configuring whatever else the box left half-installed, and
    # that failure lands on this exit status too. Ask dpkg what actually
    # happened before blaming the package we came to install.
    pkg="$(dpkg-deb -f "$TMPDIR_DL/$NAME" Package 2>/dev/null || true)"
    want="$(dpkg-deb -f "$TMPDIR_DL/$NAME" Version 2>/dev/null || true)"
    have="$(dpkg-query -W -f='${Version}' "$pkg" 2>/dev/null || true)"
    if [ -z "$want" ] || [ "$want" != "$have" ]; then
      case "$NAME" in
        *".$PLATFORM.$ARCH.deb") die "apt could not install $NAME" ;;
      esac
      cat >&2 <<EOF

error: $NAME is built for another distro, and $TAG ships no deb for $PLATFORM,
       so apt cannot satisfy its library versions. Build a package on this
       machine with 'make renderer-deb'.
EOF
      no_native_package
    fi
    echo ">> note: apt reported a failure, but $pkg $have is installed — the" >&2
    echo "   failure was another package's, left half-configured on this machine." >&2
  fi
else
  echo ">> Installing with dnf ..."
  $SUDO dnf install -y "$TMPDIR_DL/$NAME"
fi

# --- supervisor (opt-in) ------------------------------------------------------
# A box that runs only a renderer has no server to set its sound card up from;
# the supervisor does it, as on the images.
if [ "${KALINKA_SUPERVISOR:-0}" = 1 ]; then
  echo ">> Installing the supervisor ..."
  supervisor_script="$(dirname "${BASH_SOURCE[0]:-.}")/install-supervisor.sh"
  if [ -n "${KALINKA_SUPERVISOR_INSTALLER:-}" ] || [ ! -f "${BASH_SOURCE[0]:-}" ] \
     || [ ! -r "$supervisor_script" ]; then
    supervisor_script="$TMPDIR_DL/install-supervisor.sh"
    fetch "${KALINKA_SUPERVISOR_INSTALLER:-https://kalinkaplayer.com/install-supervisor.sh}" > "$supervisor_script"
  fi
  KALINKA_REPO="$REPO" bash "$supervisor_script"
fi

echo
echo ">> Done. $TAG installed."
echo "   The kalinka-renderer service is running and enabled at boot:"
echo "   systemctl status kalinka-renderer"
