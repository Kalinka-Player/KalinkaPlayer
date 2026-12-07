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
# a Debian or Ubuntu older than every deb the release has for it (a derivative
# counts as the release it is built on) or a system with neither dpkg nor rpm,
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
#                      the one beside this script or on main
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
ID="" VERSION_ID="" ID_LIKE="" UBUNTU_CODENAME="" DEBIAN_CODENAME=""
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

if [ "${KALINKA_SUPERVISOR:-0}" = 1 ]; then
  [ "$FORMAT" = deb ] \
    || die "the supervisor is packaged for Debian-based systems only; leave KALINKA_SUPERVISOR unset"
  [ "$ARCH" != armhf ] \
    || die "the supervisor has no package for 32-bit ARM; leave KALINKA_SUPERVISOR unset"
fi

have python3 || die "python3 is required to parse the release metadata"

AUTH=()
[ -n "${GITHUB_TOKEN:-}" ] && AUTH=(-H "Authorization: Bearer ${GITHUB_TOKEN}")

fetch() {  # fetch <url> -> stdout
  local url="$1"
  if have curl; then curl -fsSL "${AUTH[@]}" "$url"
  elif have wget; then wget -qO- "$url"
  else die "need 'curl' or 'wget' to download"; fi
}

download() {  # download <url> <dest>
  local url="$1" dest="$2"
  if have curl; then curl -fSL "${AUTH[@]}" -o "$dest" "$url"
  else wget -O "$dest" "$url"; fi
}

# --- resolve the release ------------------------------------------------------
if [ -n "$REQUEST" ]; then
  case "$REQUEST" in
    kalinka-renderer-v*) TAG="$REQUEST" ;;
    v*)                  TAG="kalinka-renderer-$REQUEST" ;;
    *)                   TAG="kalinka-renderer-v$REQUEST" ;;
  esac
  echo ">> Looking up release $TAG in $REPO ..."
  json="$(fetch "$API/tags/$TAG")" || die "release '$TAG' not found in $REPO"
else
  echo ">> Looking up the latest kalinka-renderer-v* release in $REPO ..."
  json="$(fetch "$API?per_page=30")" || die "could not query releases for $REPO"
fi

# Each deb carries one distro's sonames; apt refuses a fallback deb whose sonames don't fit.
PARSER="$(mktemp --suffix=.py)"
TMPDIR_DL=""
cleanup() { rm -rf "$PARSER" ${TMPDIR_DL:+"$TMPDIR_DL"}; }
trap cleanup EXIT

cat > "$PARSER" <<'PY'
import sys, json, re
fmt, arch, platform = sys.argv[1:4]
os_id, version_id, id_like, ubuntu_codename, debian_codename = sys.argv[4:9]
# Past releases, which derivatives name by codename; one missing here counts as new.
CODENAMES = {
    "ubuntu": {"xenial": "16.04", "bionic": "18.04", "cosmic": "18.10", "disco": "19.04",
               "eoan": "19.10", "focal": "20.04", "groovy": "20.10", "hirsute": "21.04",
               "impish": "21.10", "jammy": "22.04", "kinetic": "22.10", "lunar": "23.04",
               "mantic": "23.10", "noble": "24.04", "oracular": "24.10", "plucky": "25.04",
               "questing": "25.10", "resolute": "26.04"},
    "debian": {"jessie": "8", "stretch": "9", "buster": "10", "bullseye": "11",
               "bookworm": "12", "trixie": "13"},
}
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
if not rel:
    sys.stderr.write("no kalinka-renderer-v* release found\n")
    sys.exit(1)
names = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}

def built_for(name):
    m = re.search(r"\.([a-z][a-z0-9]*)-([a-z0-9.]+?)\.[a-z0-9]+\.deb$", name)
    return (m[1], m[2]) if m else (None, None)

def numeric(release):
    if re.fullmatch(r"[0-9]+(\.[0-9]+)*", release):
        return tuple(map(int, release.split(".")))
    return None

built = [built_for(n) for n in names if n.endswith(".deb")]
built_distros = {d for d, _ in built}

# A derivative takes the debs of the distro in its ID_LIKE, at the release its codename names.
def deb_distro():
    if os_id in built_distros:
        return os_id, version_id
    codenames = {"ubuntu": ubuntu_codename, "debian": debian_codename}
    for parent in id_like.split():
        if parent in codenames and parent in built_distros:
            return parent, CODENAMES[parent].get(codenames[parent], "")
    return os_id, version_id

distro, release = deb_distro()
floors = [numeric(r) for d, r in built if d == distro and numeric(r)]
too_old = bool(floors) and numeric(release) is not None and numeric(release) < min(floors)
choice = None
exact = []
if fmt == "deb" and not too_old:
    debs = sorted(n for n in names if n.endswith(f".{arch}.deb"))
    exact = [n for n in debs if built_for(n) == (distro, release)]
    family = [n for n in debs if built_for(n)[0] == distro]
    pick = next(iter(exact or family or debs), None)
    choice = names[pick] if pick else None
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
print("exact" if exact else "")
PY
parsed="$(printf '%s' "$json" | python3 "$PARSER" "$FORMAT" "$ARCH" "$PLATFORM" \
  "$ID" "$VERSION_ID" "$ID_LIKE" "$UBUNTU_CODENAME" "$DEBIAN_CODENAME")" \
  || die "failed to pick a package from the release"

mapfile -t fields <<< "$parsed"
TAG="${fields[0]}" URL="${fields[1]:-}" BUNDLE_URL="${fields[2]:-}"
BUNDLE_ARCH="${fields[3]:-}" BUNDLES_FOR="${fields[4]:-}" EXACT="${fields[5]:-}"

no_native_package() {
  echo ">> $TAG has no compatible native renderer for $PLATFORM ($ARCH)." >&2
  if [ -n "$BUNDLE_URL" ]; then
    echo "   Download the renderer Flatpak: $BUNDLE_URL" >&2
    echo "   Installation instructions: $FLATPAK_README" >&2
  else
    echo "   This release has no Flatpak for $BUNDLE_ARCH${BUNDLES_FOR:+, only for $BUNDLES_FOR}. Use the browser player or a renderer on another machine." >&2
  fi
  if [ "${KALINKA_SUPERVISOR:-0}" = 1 ]; then
    echo "   The supervisor was not installed either: it comes only with a native renderer." >&2
  fi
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
  APT_OPTS=(-o DPkg::Lock::Timeout=300)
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
      [ "$EXACT" != exact ] || die "apt could not install $NAME"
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
    fetch "${KALINKA_SUPERVISOR_INSTALLER:-https://raw.githubusercontent.com/$REPO/main/scripts/install-supervisor.sh}" > "$supervisor_script"
  fi
  KALINKA_REPO="$REPO" bash "$supervisor_script"
fi

echo
echo ">> Done. $TAG installed."
echo "   The kalinka-renderer service is running and enabled at boot:"
echo "   systemctl status kalinka-renderer"
