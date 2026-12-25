#!/usr/bin/env bash
#
# install-release.sh — install a published Kalinka backend release from GitHub.
#
# Downloads the .deb assets for a `kalinka-v*` GitHub release and installs them
# with apt so system dependencies are pulled in automatically. Every package
# in the bundle — server, plugins, SDK — is pure Python and arch-independent
# (_all), so the same artifacts install on any machine. It targets Debian 13,
# Raspberry Pi OS (64-bit) or DietPi on Debian 13, and Ubuntu 26.04. Ubuntu
# 24.04 gets the server, with the renderer left to its Flatpak.
# A plugin apt cannot install beside the rest of the bundle is left out, as the
# Bluetooth plugin is on Debian 12 and Ubuntu 24.04, whose BlueZ is too old.
#
# Some pieces ship on their own release trains and are installed alongside,
# each best-effort so a lookup failure only warns:
#
#   * the browser player (kalinka-web), released from the app repo — the
#     server serves it at its root URL, and shows an install page without it;
#   * on request, the now-playing display for a screen on this machine
#     (kalinka-kiosk), also from the app repo, in per-arch packages. It brings
#     a graphics stack, so it is only installed when asked for, and upgraded
#     once it is there;
#   * the renderer (kalinka-renderer), which is what actually plays audio, in
#     per-arch packages picked by install-renderer.sh. Installing it here is
#     what makes a plain install play sound through this machine's sound card;
#     rendering boxes elsewhere on the network run that script themselves. It
#     goes in before the bundle so this machine is never left running a new
#     server against a renderer too old to talk to it.
#
#   * the transcoder (kalinka-transcoder), in per-arch packages from this repo,
#     which converts tracks an output cannot play as they are.
#
# Re-running the script upgrades whatever is already installed, which is how
# the server's own auto-upgrade reaches all of them.
#
# Usage:
#   ./install-release.sh                 # install the latest kalinka-v* release
#   ./install-release.sh 3.2.0           # install a specific version
#   ./install-release.sh kalinka-v3.2.0  # same, full tag form
#
# Env:
#   KALINKA_REPO     owner/repo to pull the server release from (default: Kalinka-Player/KalinkaPlayer)
#   KALINKA_WEB_REPO owner/repo for the kalinka-web and kalinka-kiosk packages
#                    (default: Kalinka-Player/KalinkaAI)
#   KALINKA_WEB      set to 0 to skip installing the browser player
#   KALINKA_DISPLAY  set to 1 to install the now-playing display for a screen
#                    on this machine, and on a Raspberry Pi the KMS driver it
#                    draws through; 0 to leave an installed one un-upgraded
#   KALINKA_RENDERER set to 0 to skip installing the local renderer
#   KALINKA_RENDERER_INSTALLER  URL of the renderer installer to use instead of
#                    the published one at kalinkaplayer.com/install-renderer.sh
#                    (only needed to test an unmerged change)
#   KALINKA_TRANSCODER set to 0 to skip installing the transcoder
#   GITHUB_TOKEN     optional, only to avoid the 60-req/hr anonymous API limit
#   NO_APT_UPDATE    set to 1 to skip `apt-get update` before installing
#   KALINKA_REINSTALL set to 1 for Supervisor repair. Check and reinstall the
#                    selected components in one transaction, keep Supervisor
#                    and boot settings unchanged, and rebuild Python offline
#                    from dependencies downloaded before interrupting Core.
#
# The download runs as your user; only the install step uses sudo. Running the
# whole script under sudo is fine too.
set -euo pipefail

REPO="${KALINKA_REPO:-Kalinka-Player/KalinkaPlayer}"
API="https://api.github.com/repos/${REPO}/releases"
REQUEST="${1:-}"   # optional version or tag
SELF="${BASH_SOURCE[0]:-}"   # empty when piped into bash

have() { command -v "$1" >/dev/null 2>&1; }

die() { echo "error: $*" >&2; exit 1; }

# --- pick a privilege escalator for the install step --------------------------
SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  if have sudo; then SUDO="sudo"; else
    die "not root and 'sudo' not found — re-run as root or install sudo"
  fi
fi

have python3 || die "python3 is required (it is also a runtime dependency of the server)"

PRETTY_NAME=""
[ -r /etc/os-release ] && . /etc/os-release

# apt refuses the server on an older system python3, whatever comes first on PATH.
SYSTEM_PYTHON=/usr/bin/python3
[ -x "$SYSTEM_PYTHON" ] || SYSTEM_PYTHON=python3
if ! python_version="$("$SYSTEM_PYTHON" -c 'import sys
print("%d.%d.%d" % sys.version_info[:3])
sys.exit(sys.version_info < (3, 11))')"; then
  [ -n "$python_version" ] || die "$SYSTEM_PYTHON does not run, and the server needs it"
  die "Kalinka needs Python 3.11 or newer, and ${PRETTY_NAME:-this system} has Python ${python_version}.
  It installs on Debian 13, Raspberry Pi OS (64-bit) or DietPi on Debian 13, or Ubuntu 26.04:
  https://github.com/Kalinka-Player/KalinkaPlayer/blob/main/docs/installation.md#d-install-with-one-command"
fi

# --- fetch helpers (curl or wget) ---------------------------------------------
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

# The sibling script when run from a checkout, else the published one, downloaded.
installer_script() {  # installer_script <name> <url> [override URL] -> path
  if [ -z "${3:-}" ] && [ -f "$SELF" ] && [ -r "$(dirname "$SELF")/$1" ]; then
    echo "$(cd "$(dirname "$SELF")" && pwd)/$1"
  else
    download "${3:-$2}" "$TMPDIR_DL/$1" >&2 && echo "$TMPDIR_DL/$1"
  fi
}

# Supervisor downloads this one file. Share the inventory and version checks
# with ordinary upgrades without relying on the application or its venv.
repair_dir="$(mktemp -d)"
trap 'rm -rf "$repair_dir"' EXIT
cat > "$repair_dir/repair.py" <<'REPAIR_PY'
"""Use only system Python, even when Core's entire environment is missing."""

import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

SERVER = "kalinka-server"
SDK = "kalinka-plugin-sdk"
RENDERER = "kalinka-renderer"
# C++ programs, each with a release train and a deb per distribution.
NATIVE = {RENDERER, "kalinka-transcoder"}
WEB = {"kalinka-web", "kalinka-kiosk"}
PLUGINS = {
    "kalinka-plugin-" + name
    for name in ("bluetooth", "dummydevice", "jamendo", "localfiles", "musiccast", "upnp")
}
STATE = Path("/var/lib/kalinka-repair")
CORE = Path("/var/lib/kalinka")
INSTALL = Path("/opt/kalinka")
VENV = INSTALL / "venv"
CONFIG = Path("/etc/kalinka/kalinka_conf.cfg")
GUARD = Path("/etc/systemd/system/kalinka.service.d/90-reinstall-guard.conf")
DROP_IN = Path("/run/systemd/system/kalinka.service.d/90-reinstall.conf")
APT = ["apt-get", "-o", "DPkg::Lock::Timeout=300"]


def require(condition, reason):
    if not condition:
        sys.exit("error: " + reason)


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def run(*args, **kw):
    subprocess.run(args, check=True, **kw)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def space(path, size, files):
    s = os.statvfs(path)
    require(s.f_bavail * s.f_frsize >= size + 128 * 1024**2, f"insufficient space on {path}")
    require(not s.f_files or s.f_favail >= files + 1024, f"insufficient free inodes on {path}")


def check_version(name, old, new):
    if old and old != new:
        require(
            subprocess.call(["dpkg", "--compare-versions", new, "gt", old]) == 0,
            f"refusing to downgrade {name} from {old} to {new}. Wait for a compatible fix.",
        )


def inventory():
    rows = output(
        "dpkg-query", "-W", "-f=${Package}\t${db:Status-Abbrev}\t${Version}\t${Architecture}\n"
    )
    installed, held, removed = {}, set(), set()
    for row in rows.splitlines():
        name, status, version, arch = row.split("\t")
        if status[0] == "h":
            held.add(name)
        if status[1] in "nc":
            if status[0] in "rp":
                removed.add(name)
            continue
        require(
            status[1:] == "i ",
            f"dpkg reports {name} {version} in state {status!r}. Check dpkg --audit.",
        )
        installed[name] = None if name in installed else [version, arch]
    return installed, held, removed


def members(installed, prior, removed):
    return {SERVER, SDK} | (
        (set(installed) | (set(prior) - removed)) & (PLUGINS | WEB | NATIVE)
    )


def explicit_removals(logdir, since):
    # Packages without conffiles can vanish from dpkg-query after apt remove.
    # Only an explicit request naming the package counts. A dependency solver
    # removing a package as collateral damage is exactly what we want to repair.
    excluded = set()
    for path in logdir.glob("history.log*"):
        if path.stat().st_mtime < since:
            continue
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", errors="replace") as log:
            for entry in log.read().split("\n\n"):
                date = re.search(r"^Start-Date: (.+)$", entry, re.M)
                command = re.search(r"^Commandline: (.+)$", entry, re.M)
                if not date or not command:
                    continue
                started = time.mktime(time.strptime(date[1], "%Y-%m-%d %H:%M:%S"))
                if started < int(since):
                    continue
                words = command[1].split()
                if {"remove", "purge"} & set(words):
                    excluded.update(
                        word.partition(":")[0] for word in words if word.startswith("kalinka-")
                    )
    return excluded


def read_record(name):
    path = STATE / name
    return json.loads(path.read_text()) if path.exists() else {}


def save(name, data):
    atomic_write(STATE / name, json.dumps(data))


def atomic_write(path, text):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def version_floor(versions, *, advance=False):
    # postinst can start a writer even if APT ultimately fails or Core is later removed.
    floor = read_record("versions.json")
    for package in sorted(versions, key=lambda name: (name != SERVER, name)):
        check_version(package, floor.get(package), versions[package])
    if advance:
        save("versions.json", floor | versions)


def read_player_file(path, limit):
    # Core owns these paths. Never follow links, wait on FIFOs or read devices as root.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        require(stat.S_ISREG(os.fstat(fd).st_mode), f"expected a regular file at {path}")
        data = f.read(limit + 1)
        require(len(data) <= limit, f"file too large at {path}")
        return data


def server_id():
    return str(uuid.UUID(read_player_file(CORE / "server_id", 4096).decode("ascii").strip()))


def fetch(url, dest=None):
    command = ["curl", "-q", "-fsSL", "--proto", "=https", "--retry", "2"]
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        command += ["-H", "Authorization: Bearer " + token]
    if dest is None:
        return subprocess.check_output([*command, url])
    run(*command, "-o", dest, url)


def published(repo):
    # A train with no schedule can be pages behind the ones that release often.
    page, full = 1, True
    while full:
        url = f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}"
        data = json.loads(fetch(url))
        yield from data
        page, full = page + 1, len(data) == 100


def release(repo, prefix, tag=""):
    if tag:
        url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
        releases = [json.loads(fetch(url))]
    else:
        releases = published(repo)
    for item in releases:
        label = item["tag_name"]
        if not label.startswith(prefix) or item.get("draft") or item.get("prerelease"):
            continue
        require(not tag or label == tag, "unexpected release tag")
        version = label[len(prefix) :]
        require(re.fullmatch(r"\d+\.\d+\.\d+", version), f"invalid stable release {label}")
        assets = {a["name"]: a for a in item["assets"]}
        require(len(assets) == len(item["assets"]), f"duplicate assets in {label}")
        return version, assets
    sys.exit(f"error: no eligible {prefix} release. Wait for a compatible fix.")


def checksums(assets):
    if "SHA256SUMS" not in assets:
        return {}
    entries = {}
    for line in fetch(assets["SHA256SUMS"]["browser_download_url"]).decode().splitlines():
        value, filename = line.split(maxsplit=1)
        name = filename.lstrip("*").removeprefix("./")
        require(
            name not in entries and re.fullmatch("[a-fA-F0-9]{64}", value),
            f"duplicate or invalid checksum for {name}",
        )
        entries[name] = value.lower()
    return entries


def select(repo, app_repo, tag, wanted, platform, arch):
    version, assets = release(repo, "kalinka-v", tag)
    sums = checksums(assets)
    result = {}

    def add(name, filename, ver, architecture):
        require(name not in result, f"duplicate package {name}")
        require(filename in assets, f"missing release asset {filename}")
        asset = assets[filename]
        sha = asset.get("digest") or ""
        if "SHA256SUMS" in assets:
            require(filename in sums, f"missing checksum for {filename}")
            require(
                not sha or sha == "sha256:" + sums[filename],
                f"conflicting checksums for {filename}",
            )
            sha = "sha256:" + sums[filename]
        require(re.fullmatch(r"sha256:[0-9a-f]{64}", sha), f"no SHA-256 for {filename}")
        result[name] = (filename, asset["browser_download_url"], [ver, architecture, sha[7:]])

    for filename in assets:
        if not filename.endswith(".deb"):
            continue
        match = re.fullmatch(r"([a-z0-9-]+)_(\d+\.\d+\.\d+)_all\.deb", filename)
        require(match and match[1] in PLUGINS | {SERVER, SDK}, f"unexpected package {filename}")
        name, ver = match.groups()
        require(name == SDK or ver == version, f"{filename} does not belong to {version}")
        if name in wanted:
            add(name, filename, ver, "all")
    if WEB & wanted:
        ver, assets = release(app_repo, "v")
        sums = checksums(assets)
        for name in WEB & wanted:
            target = "all" if name == "kalinka-web" else arch
            add(name, f"{name}_{ver}_{target}.deb", ver, target)
    if platform == "raspbian-13" and arch == "arm64":
        platform = "debian-13"
    for name in sorted(NATIVE & wanted):
        ver, assets = release(repo, name + "-v")
        sums = checksums(assets)
        add(name, f"{name}-{ver}.{platform}.{arch}.deb", ver, arch)
    require(
        result.keys() == wanted,
        "missing required packages: " + ", ".join(sorted(wanted - result.keys())),
    )
    return result


def deb_info(path):
    return [
        output("dpkg-deb", "-f", path, field) for field in ("Package", "Version", "Architecture")
    ]


def check_protocol(core, header):
    # Read declarations as data. Do not import the candidate application as root.
    def bound(data, pattern):
        values = re.findall(pattern + rb"\s*=\s*(\d+)", data, re.M)
        require(len(values) == 1, "unknown renderer protocol range")
        return int(values[0])

    low = max(
        bound(core, rb"^MIN_PROTOCOL_VERSION"), bound(header, rb"\bkMinRendererProtocolVersion")
    )
    high = min(bound(core, rb"^PROTOCOL_VERSION"), bound(header, rb"\bkMaxRendererProtocolVersion"))
    require(low <= high, "local renderer and Core have incompatible protocol ranges")


def parse_plan(report, targets, held):
    """Reject unsupported simulations. The v3 hook also checks the locked transaction."""
    planned, configured = {}, set()
    for line in report.splitlines():
        step, _, command = line.partition(" ")
        require(step not in ("Remv", "Purg"), f"unacceptable package operation: {line}")
        if step not in ("Inst", "Conf"):
            continue
        match = re.fullmatch(
            r"([\w+.-]+)(?::[\w-]+)?(?: \[([^]]+)\])? \((\S+) .* \[([\w-]+)\]\)(?: \[.*\])?",
            command,
        )
        require(match, f"unrecognized apt action: {line}")
        name, old, version, arch = match.groups()
        if step == "Conf":
            require(
                name not in configured and planned.get(name) == [version, arch],
                f"unexpected configuration: {line}",
            )
            configured.add(name)
            continue
        require(name not in planned and name not in held, f"duplicate or held package {name}")
        check_version(name, old, version)
        if name not in targets:
            require(not name.startswith("kalinka-"), f"unplanned Kalinka change: {name}")
            require(
                not re.match(r"^(?:lib)?python3(?:$|[.-])", name),
                f"review Python change separately: {name}",
            )
            require(not old, f"update system dependency separately: {name}")
            print(f">> New dependency: {name} {version} ({arch})")
        planned[name] = [version, arch]
    require(configured == planned.keys(), "incomplete apt configuration plan")
    for name, target in targets.items():
        require(planned.get(name) == target, f"apt did not select the expected {name} {target[0]}")
    return planned


def verify_actions(stream, expected):
    require(stream.readline().rstrip() == "VERSION 3", "APT hook protocol version 3 required")
    # Discard APT configuration. It can contain credentials.
    while (line := stream.readline()) != "\n":
        require(line, "truncated APT header")
    unpacked, configured = set(), set()
    for line in stream:
        fields = line.split()
        require(len(fields) == 9, "unrecognized APT action")
        name, old, oa, _, relation, new, arch, _, action = fields
        require(
            name in expected
            and expected[name][:4] == [old, oa, new, arch]
            and relation == ("=" if new == old else "<"),
            f"APT plan changed for {name}",
        )
        if action == "**CONFIGURE**":
            require(
                name in unpacked and name not in configured, f"unexpected configuration: {name}"
            )
            configured.add(name)
        else:
            path = Path(action)
            require(
                name not in unpacked and path.is_absolute() and digest(path) == expected[name][4],
                f"unexpected package action or bytes for {name}",
            )
            unpacked.add(name)
    require(configured == unpacked == expected.keys(), "incomplete APT transaction")


def apt_plan(stage, debs, targets, installed, held):
    require(not output("dpkg", "--audit"), "unfinished package operations. Check dpkg --audit")
    if os.environ.get("NO_APT_UPDATE") == "1":
        # Stable base indexes can legitimately be months old. The Release
        # expiry is authoritative for rotating updates and security pockets.
        from email.utils import parsedate_to_datetime

        indexes = list(Path("/var/lib/apt/lists").glob("*InRelease"))
        require(indexes, "no authenticated APT indexes. Refresh before repair")
        for path in indexes:
            expiry = re.search(r"^Valid-Until: (.+)$", path.read_text(), re.M)
            if expiry:
                require(
                    parsedate_to_datetime(expiry[1]).timestamp() > time.time(),
                    "expired APT index. Refresh before repair",
                )
    else:
        run(*APT, "update", "--error-on=any")
    run(*APT, "check")
    cache = stage / "archives"
    cache.mkdir()
    command = APT + [
        "-y",
        "--reinstall",
        "--no-remove",
        "--no-install-recommends",
        "-o",
        f"Dir::Cache::archives={cache}/",
    ]
    install = ["install", *debs.values()]
    try:
        simulation = output(*command, "-s", *install)
    except subprocess.CalledProcessError as exc:
        print(exc.output, file=sys.stderr)
        sys.exit("error: APT refused the repair plan. No player packages were changed.")
    planned = parse_plan(simulation, {k: v[:2] for k, v in targets.items()}, held)
    run(*command, "--download-only", *install)
    # Local .debs stay at their paths. Only repository dependencies land in the cache.
    hashes = {k: v[2] for k, v in targets.items()}
    for path in cache.glob("*.deb"):
        name, ver, arch = deb_info(path)
        require(
            name not in hashes and planned.get(name) == [ver, arch],
            f"unexpected dependency archive {path.name}",
        )
        hashes[name] = digest(path)
    require(planned.keys() == hashes.keys(), "APT did not stage the complete transaction")
    approved = {}
    for name, target in planned.items():
        prior = installed.get(name, ["-", "-"])
        require(
            prior is not None and (name in targets or name not in installed),
            f"unexpected installed dependency {name}",
        )
        approved[name] = [*prior, *target, hashes[name]]
    return command, install, approved


def wheel_name(path):
    return path.name.split("-", 1)[0].lower().replace("_", "-")


def sdk_contents(path):
    # Each app release rebuilds the SDK wheel, even at the same SDK version.
    # Pin the files and permissions independently of ZIP timestamps/order.
    files = {}
    with zipfile.ZipFile(path) as wheel:
        for member in wheel.infolist():
            require(member.filename not in files, "duplicate SDK wheel member")
            with wheel.open(member) as f:
                sha = hashlib.file_digest(f, "sha256").hexdigest()
            files[member.filename] = [member.external_attr >> 16, sha]
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def check_environment(env, targets):
    from importlib.metadata import distributions

    require((env / "bin/kalinka-server").is_file(), "missing Core entry point")
    paths = list(env.glob("lib/python*/site-packages"))
    versions = {d.name.lower().replace("_", "-"): d.version for d in distributions(path=paths)}
    for name in targets.keys() - WEB - NATIVE:
        require(
            versions.get(name) == targets[name][0], f"wrong installed Python version for {name}"
        )


def download_wheels(cmd, cache, external):
    if not external:
        run(*cmd)
        return
    print(">> Checking external wheels:", ", ".join(p.name for p in external))
    if subprocess.call([*cmd, *external]) == 0:
        return
    # Retry only on failure. Keep compatible plugins together so their joint
    # requirements also resolve. Never use a partial download as a wheelhouse.
    compatible = []
    for wheel in external:
        shutil.rmtree(cache, ignore_errors=True)
        if subprocess.call([*cmd, *compatible, wheel]) == 0:
            compatible.append(wheel)
        else:
            print(f">> Could not resolve {wheel.name}. Preserving plugin files and settings.")
    shutil.rmtree(cache, ignore_errors=True)
    run(*cmd, *compatible)


def constraints(stage, targets):
    path = stage / "unpack" / "opt/kalinka/constraints.txt"
    if path.is_file():
        require(path.stat().st_size > 0, "empty release constraints.txt")
        return ["--constraint", path]
    # Older published bundles predate release pins.
    require(
        tuple(map(int, targets[SERVER][0].split("."))) < (5, 27, 0),
        "missing release constraints.txt",
    )
    return []


def stage_wheels(stage, debs, targets, repo, previous):
    # Extract verified Python packages only. Neither postinst nor setup runs here.
    tree = stage / "unpack"
    packages = debs.keys() - WEB - NATIVE
    for name in packages:
        run("dpkg-deb", "-x", debs[name], tree)
    payload = tree / "opt/kalinka"
    wheels = sorted((payload / "wheels").glob("*.whl"))
    require(
        len(wheels) == len(packages) and {wheel_name(w) for w in wheels} == packages,
        "missing or duplicate bundled Python wheel",
    )
    for wheel in wheels:
        name = wheel_name(wheel)
        require(
            wheel.name.split("-")[1] == targets[name][0], f"wrong Python distribution for {name}"
        )
        if name == SERVER and RENDERER in targets:
            tag = "kalinka-renderer-v" + targets[RENDERER][0]
            header = fetch(
                f"https://raw.githubusercontent.com/{repo}/{tag}/packages/kalinka-renderer/src/Protocol.h"
            )
            with zipfile.ZipFile(wheel) as archive:
                check_protocol(archive.read("kalinka_server/renderer_ws_handler.py"), header)

    # Only the incoming deb's optional package allowlist can supply pip specs.
    # Observe installed metadata even if the old interpreter cannot run.
    installed = {
        wheel_name(p)
        for root in (VENV, INSTALL / ".venv-before-repair")
        for p in root.glob("lib/python*/site-packages/*.dist-info")
    }
    if not (VENV / "pyvenv.cfg").exists():
        installed.update(previous.get("extras", []))
    extras, selected_extras = set(), set()
    for manifest in (payload / "allowed_packages").glob("*.json"):
        for key, item in json.loads(manifest.read_text())["packages"].items():
            name = key.replace("_", "-").lower()
            if name in installed:
                selected_extras.add(name)
                extras.add(item["pip_spec"])

    external = []
    for wheel in sorted((INSTALL / "wheels").glob("*.whl")):
        name = wheel_name(wheel)
        if name in PLUGINS | {SDK, SERVER}:
            # The active bootstrap would pick a newer side-loaded wheel over our target.
            require(
                name in targets,
                f"unmanaged bundled wheel {wheel.name}. Inspect /opt/kalinka/wheels",
            )
            if wheel.name not in {w.name for w in wheels}:
                check_version(name, wheel.name.split("-")[1], targets[name][0])
        else:
            external.append(wheel)

    env = stage / "probe"
    run(sys.executable, "-I", "-m", "venv", env)
    pip = [
        env / "bin/python",
        "-I",
        "-m",
        "pip",
        "--disable-pip-version-check",
        "--no-input",
        "--quiet",
    ]
    cache = stage / "wheelhouse"
    cmd = [
        *pip,
        "download",
        "--only-binary=:all:",
        "--dest",
        cache,
        "--index-url",
        "https://www.piwheels.org/simple",
        "--extra-index-url",
        "https://pypi.org/simple",
        *constraints(stage, targets),
        *wheels,
        *sorted(extras),
    ]
    download_wheels(cmd, cache, external)
    artifacts = sorted(cache.glob("*.whl"))
    require(packages <= {wheel_name(p) for p in artifacts}, "missing staged wheel")
    with_files = 0
    unpacked = 0
    for path in artifacts:
        with zipfile.ZipFile(path) as archive:
            unpacked += sum(info.file_size for info in archive.infolist())
            with_files += len(archive.infolist())
    space(stage, 2 * unpacked, 2 * with_files)
    run(
        *pip,
        "install",
        "--no-index",
        "--only-binary=:all:",
        *constraints(stage, targets),
        *artifacts,
    )
    run(*pip, "check")
    check_environment(env, targets)
    shutil.rmtree(env)
    return (
        {str(w): digest(w) for w in artifacts},
        2 * unpacked,
        2 * with_files,
        sorted(selected_extras),
    )


def check_capacity(debs, env_size, env_files):
    # Our hand-built packages can omit Installed-Size. Count the payload,
    # including newly resolved system dependencies, and combine shared mounts.
    filesystems = {}

    def account(path, size, files):
        while not path.exists():
            path = path.parent
        record = filesystems.setdefault(path.stat().st_dev, [path, 0, 0])
        record[1] += size
        record[2] += files

    account(INSTALL, env_size, env_files)
    account(Path("/var"), 0, 0)
    for deb in debs:
        with subprocess.Popen(["dpkg-deb", "--fsys-tarfile", deb], stdout=subprocess.PIPE) as proc:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as payload:
                for entry in payload:
                    parts = Path(entry.name).parts
                    if parts:
                        account(Path("/") / parts[0], entry.size + 4096, 1)
            proc.stdout.read()
            require(proc.wait() == 0, f"cannot size {deb.name}")
    for mount, size, files in filesystems.values():
        space(mount, size, files)


def fingerprint():
    return digest(Path("/var/lib/dpkg/status"))


def prepare_runtime(stage, plan):
    # Called by APT under its package locks, before any maintainer scripts.
    verify_actions(sys.stdin, plan["actions"])
    require(
        fingerprint() == plan["status"] and server_id() == plan["identity"],
        "installed state changed during preparation. Retry Reinstall",
    )
    require(
        core_endpoint() == plan["endpoint"],
        "Core address changed during preparation. Retry Reinstall",
    )
    for wheel, sha in plan["wheels"].items():
        require(digest(Path(wheel)) == sha, "staged wheel changed")
    old = INSTALL / ".venv-before-repair"
    require(not VENV.is_symlink() and not old.is_symlink(), "unexpected environment link")
    require(
        not old.exists() or read_record("attempt.json"), "inspect the saved venv before retrying"
    )
    require(not (CORE / "plugin-request.json").exists(), "plugin transaction queued during repair")
    # The outgoing SDK prerm uninstalls the SDK even on a same-version reinstall.
    # Keep both the saved and the proposed environment out of its reach.
    print(">> Verified APT transaction. Stopping Core ...", flush=True)
    DROP_IN.unlink(missing_ok=True)
    # The second trigger exists only during the supervised first start, never after reboot.
    atomic_write(
        GUARD,
        f"[Unit]\nConditionPathExists=|!{STATE}/attempt.json\nConditionPathExists=|{DROP_IN}\n",
    )
    run("systemctl", "daemon-reload")
    save("attempt.json", plan["record"])
    version_floor({name: v[0] for name, v in plan["record"]["packages"].items()}, advance=True)
    run("systemctl", "stop", "kalinka.service")
    if VENV.exists():
        if old.exists():
            # The backup predates the interrupted replacement.
            shutil.rmtree(VENV)
        else:
            VENV.rename(old)
    (stage / "approved").touch()


def core_endpoint():
    # Resolve the same local IPv4 interface as Core. Never use a configured host or proxy.
    def unique_fields(pairs):
        fields = dict(pairs)
        require(len(fields) == len(pairs), "duplicate field in Core configuration")
        return fields

    try:
        settings = json.loads(read_player_file(CONFIG, 8 * 1024**2), object_pairs_hook=unique_fields)
    except FileNotFoundError:
        settings = {}
    require(isinstance(settings, dict), "invalid Core configuration")
    interface = settings.get("base_config.server.interface", "all")
    port = settings.get("base_config.server.port", 8000)
    require(type(port) is int and 1 <= port <= 65535, "invalid Core port")
    host = "127.0.0.1"
    if interface != "all":
        require(
            isinstance(interface, str) and 0 < len(interface.encode()) < 16,
            "invalid Core interface",
        )
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            address = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", interface.encode()))
        host = socket.inet_ntoa(address[20:24])
    return f"http://{host}:{port}"


def main_pid():
    pid = output("systemctl", "show", "--property=MainPID", "--value", "kalinka.service")
    require(
        pid.isdecimal() and int(pid) > 0, "Core exited during startup. Check journalctl -u kalinka"
    )
    return pid


def core_response(url):
    response = subprocess.check_output(
        [
            "curl",
            "-q",
            "-fs",
            "--noproxy",
            "*",
            "--max-time",
            "2",
            "--max-filesize",
            "65536",
            url,
        ],
        timeout=4,
    )
    return json.loads(response)


def wait_ready(version, identity, timeout=180):
    endpoint = core_endpoint()
    pid = main_pid()
    deadline = time.monotonic() + timeout
    healthy_since = None
    while time.monotonic() < deadline:
        require(main_pid() == pid, "Core restarted during validation")
        try:
            data = core_response(endpoint + "/server/version")
            require(
                isinstance(data, dict) and data.get("server_version") == version,
                "unexpected Core version on the configured port",
            )
            # A second Core can answer on this port while the new process is still starting.
            sessions = core_response(endpoint + "/renderer/sessions")
            require(
                isinstance(sessions, dict) and sessions.get("server_id") == identity,
                "unexpected player identity on the configured port",
            )
        except (subprocess.SubprocessError, ValueError):
            healthy_since = None
        else:
            if healthy_since is None:
                healthy_since = time.monotonic()
            elif time.monotonic() - healthy_since >= 3:
                require(main_pid() == pid, "Core restarted during validation")
                run("systemctl", "is-active", "--quiet", "kalinka.service")
                return
        time.sleep(1)
    sys.exit("error: Core never became ready. Check journalctl -u kalinka and retry Reinstall.")


def install_runtime(stage, wheels, record):
    targets = record["packages"]
    print(">> Rebuilding the Python environment from verified wheels ...")
    run(sys.executable, "-I", "-m", "venv", VENV)
    pip = [
        VENV / "bin/python",
        "-I",
        "-m",
        "pip",
        "--disable-pip-version-check",
        "--no-input",
        "--quiet",
    ]
    for wheel, sha in wheels.items():
        require(digest(Path(wheel)) == sha, "wheel changed during package installation")
    run(*pip, "install", "--no-index", "--only-binary=:all:", *constraints(stage, targets), *wheels)
    run(*pip, "check")
    check_environment(VENV, targets)
    # Bootstrap normally tries every side-loaded wheel, even one we rejected.
    # Point its roots at just the verified environment for this first start.
    startup = stage / "startup"
    startup.mkdir()
    (startup / "venv").symlink_to(VENV)
    try:
        # Only this start may bypass the guard, even if SIGKILL leaves the drop-in behind.
        with tempfile.NamedTemporaryFile(dir=startup) as permit:
            fd = f"/proc/{os.getpid()}/fd/{permit.fileno()}"
            atomic_write(
                DROP_IN,
                "[Service]\nRestart=no\nEnvironment=PIP_NO_INDEX=1\n"
                f"ExecCondition=+/usr/bin/test {fd} -ef {permit.name}\n"
                f"Environment=KALINKA_INSTALL_DIR={startup}\n"
                f"Environment=KALINKA_STATE_DIR={startup}\n",
            )
            run("systemctl", "daemon-reload")
            run("systemctl", "reset-failed", "kalinka.service")
            run("systemctl", "start", "kalinka.service")
        run(*pip, "check")
        check_environment(VENV, targets)
        wait_ready(targets[SERVER][0], record["identity"])
        require(server_id() == record["identity"], "server identity changed on startup")
        save("inventory.json", record)
    except BaseException:
        run("systemctl", "stop", "kalinka.service")
        raise
    finally:
        DROP_IN.unlink(missing_ok=True)
        run("systemctl", "daemon-reload")


def check_upgrade(paths):
    installed, held, _ = inventory()
    require(installed.get(SERVER), "cannot identify installed Core version")
    packages = {p.name.split("_")[0]: p for p in paths}
    missing = (PLUGINS & installed.keys()) - packages.keys()
    require(not missing, f"release omits installed plugins: {sorted(missing)}")
    require(not held & packages.keys(), f"held packages: {sorted(held & packages.keys())}")
    previous = read_record("inventory.json").get("packages", {})
    for name, path in packages.items():
        version = path.name.split("_")[1]
        if name in previous:
            old, _, sha = previous[name]
            check_version(name, old, version)
            if name != SDK or packages[SERVER].name.split("_")[1] == previous[SERVER][0]:
                require(
                    old != version or digest(path) == sha, f"published bytes changed for {name}"
                )


def repair(stage, repo, app_repo, tag, platform):
    status = fingerprint()
    installed, held, removed = inventory()
    identity = server_id()
    endpoint = core_endpoint()
    confirmed = read_record("inventory.json")
    attempt = read_record("attempt.json")
    for record in (confirmed, attempt):
        require(
            not record or record["identity"] == identity,
            "server identity differs from repair record",
        )
    require(installed.get(SERVER) or confirmed or attempt, "cannot identify installed Core version")
    if attempt:
        print(">> Previous repair incomplete. Checking its package set and version floor.")
    prior = (attempt or confirmed).get("packages", {})
    if not prior:
        print(
            ">> No prior repair inventory. Using dpkg membership, leaving absent plugins unselected."
        )
    if prior.keys() - installed.keys():
        saved = STATE / ("attempt.json" if attempt else "inventory.json")
        removed.update(explicit_removals(Path("/var/log/apt"), saved.stat().st_mtime))
    wanted = members(installed, prior, removed)
    for name in sorted(wanted - installed.keys()):
        print(f">> Restoring missing package {name}")
    require(not wanted & held, f"held packages: {sorted(wanted & held)}")
    arch = output("dpkg", "--print-architecture")
    print(f">> Repair preflight on {platform} {arch}")
    selected = select(repo, app_repo, tag, wanted, platform, arch)
    targets = {k: v[2] for k, v in selected.items()}
    version_floor({name: target[0] for name, target in targets.items()})
    for name in sorted(targets, key=lambda n: (n != SERVER, n)):
        version, architecture, sha = targets[name]
        if name in installed:
            require(
                installed[name] and installed[name][1] == architecture,
                f"unexpected architecture for {name}",
            )
            check_version(name, installed[name][0], version)
        for record in (confirmed, attempt):
            previous = record.get("packages", {})
            if name in previous:
                old = previous[name]
                check_version(name, old[0], version)
                # The SDK's Debian archive can be repacked in a different app release.
                if name != SDK or previous[SERVER][0] == targets[SERVER][0]:
                    require(
                        old[0] != version or old[2] == sha,
                        f"published bytes changed for {name} {version}",
                    )
        print(f"   {name} {version} ({architecture})")
    require(
        not (CORE / "plugin-request.json").exists(),
        "pending plugin transaction. Resolve it before repair",
    )
    pending = (CORE / "pending_installs.json").exists()
    if pending:
        print(">> Skipping queued optional installs during repair.")
    space(stage, 0, 0)
    debs = {}
    for name, (filename, url, target) in selected.items():
        path = stage / filename
        fetch(url, path)
        require(digest(path) == target[2], f"checksum mismatch for {name}")
        require(deb_info(path) == [name, *target[:2]], f"unexpected control fields for {name}")
        debs[name] = path

    command, install, actions = apt_plan(stage, debs, targets, installed, held)
    print(">> Staging Python wheels before stopping Core ...")
    wheels, size, files, extras = stage_wheels(stage, debs, targets, repo, attempt or confirmed)
    check_capacity([*debs.values(), *(stage / "archives").glob("*.deb")], size, files)
    sdk = sdk_contents(next(Path(path) for path in wheels if wheel_name(Path(path)) == SDK))
    for previous in (confirmed, attempt):
        if previous.get("sdk_contents") and previous["packages"][SDK][0] == targets[SDK][0]:
            require(
                previous["sdk_contents"] == sdk, "same SDK version now has different wheel contents"
            )
    record = dict(
        identity=identity,
        packages=targets,
        sdk_contents=sdk,
        platform=platform,
        architecture=arch,
        extras=extras,
    )
    plan = dict(
        status=status,
        identity=identity,
        endpoint=endpoint,
        actions=actions,
        wheels=wheels,
        record=record,
    )
    (stage / "plan.json").write_text(json.dumps(plan))
    (stage / "plan.json").chmod(0o600)
    hook = stage / "verify.py"
    shutil.copyfile(__file__, hook)
    print(">> Applying only the verified package plan ...")
    # Local .debs require APT's acquire step even when already on disk.
    run(
        *command,
        "-o",
        f"DPkg::Pre-Install-Pkgs::={sys.executable} -I {hook} verify",
        "-o",
        f"DPkg::Tools::Options::{sys.executable}::Version=3",
        *install,
    )
    require((stage / "approved").exists(), "APT did not verify the repair")
    actual, after_holds, _ = inventory()
    require(after_holds == held and server_id() == identity, "holds or server identity changed")
    for name, action in actions.items():
        require(
            actual.get(name) == action[2:4], f"{name} was not installed at the approved version"
        )
    require(not output("dpkg", "--audit"), "dpkg reports incomplete installation")
    install_runtime(stage, wheels, record)
    (STATE / "attempt.json").unlink()
    GUARD.unlink()
    run("systemctl", "daemon-reload")
    old = INSTALL / ".venv-before-repair"
    if old.exists():
        shutil.rmtree(old)
    if pending:
        print(">> Core rebuilds its optional package queue. Request any one-off extras again.")
    print(f">> Done. kalinka-v{targets[SERVER][0]} installed.")


if __name__ == "__main__":
    os.environ.update(LC_ALL="C", DEBIAN_FRONTEND="noninteractive")
    try:
        if sys.argv[1] in ("check-upgrade", "check-floor", "record-floor"):
            paths = [Path(path) for path in sys.argv[2:]]
            versions = {p.name.split("_")[0]: p.name.split("_")[1] for p in paths}
            version_floor(versions, advance=sys.argv[1] == "record-floor")
            if sys.argv[1] == "check-upgrade":
                check_upgrade(paths)
        elif sys.argv[1:] == ["verify"]:
            stage = Path(__file__).parent
            prepare_runtime(stage, json.loads((stage / "plan.json").read_text()))
        else:
            # Disk-backed even on a Pi with /tmp in RAM. Only root may write it.
            with tempfile.TemporaryDirectory(dir="/var/cache", prefix="kalinka-repair-") as tmp:
                stage = Path(tmp)
                stage.chmod(0o755)  # _apt traverses this directory
                repair(stage, *sys.argv[1:])
    except (
        OSError,
        subprocess.CalledProcessError,
        KeyError,
        ValueError,
        zipfile.BadZipFile,
        tarfile.TarError,
    ) as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            sys.exit(
                f"error: {Path(exc.cmd[0]).name} failed ({exc.returncode}). See repair output above."
            )
        sys.exit(f"error: repair failed: {exc}")
REPAIR_PY
# Keep the normal upgrade and Reinstall paths serialized through first startup.
$SUDO mkdir -p /var/lib/kalinka-repair
exec 9</var/lib/kalinka-repair
flock -n 9 || die "another Kalinka installation is running"
if [ "${KALINKA_REINSTALL:-0}" = 1 ]; then
  case "$REQUEST" in
    "") TAG="" ;;
    kalinka-v*) TAG="$REQUEST" ;;
    v*) TAG="kalinka-$REQUEST" ;;
    *) TAG="kalinka-v$REQUEST" ;;
  esac
  $SUDO "$SYSTEM_PYTHON" -I -u "$repair_dir/repair.py" "$REPO" \
    "${KALINKA_WEB_REPO:-Kalinka-Player/KalinkaAI}" "$TAG" "${ID:-unknown}-${VERSION_ID:-unknown}"
  exit 0
fi

# --- resolve the release ------------------------------------------------------
if [ -f /var/lib/kalinka-repair/attempt.json ]; then
  die "unfinished repair. Use Supervisor Reinstall before upgrading."
fi
# A missing or half-configured package on an existing player must never enable
# the fresh-install fallback. Check this before fetching or running any helper.
audit="$(dpkg --audit)" || die "cannot audit the package database"
[ -z "$audit" ] || die "unfinished package operations. Check dpkg --audit."
upgrading=0
state="$(dpkg-query -W -f='${db:Status-Status}' kalinka-server 2>/dev/null)" \
  || [ "$?" = 1 ] || die "cannot read the installed Core version"
case "$state" in
  installed) upgrading=1 ;;
  ""|not-installed|config-files)
    if [ -e /var/lib/kalinka/server_id ] || [ -e /var/lib/kalinka-repair/inventory.json ]; then
      die "Core is missing on an existing player. Check dpkg and the last installed version before repair."
    fi ;;
  *) die "kalinka-server is ${state}. Check dpkg --audit before upgrading." ;;
esac
TAG=""
if [ -n "$REQUEST" ]; then
  case "$REQUEST" in
    kalinka-v*) TAG="$REQUEST" ;;
    v*)         TAG="kalinka-$REQUEST" ;;
    *)          TAG="kalinka-v$REQUEST" ;;
  esac
  echo ">> Looking up release $TAG in $REPO ..."
  json="$(fetch "$API/tags/$TAG")" || die "release '$TAG' not found in $REPO"
else
  echo ">> Looking up the latest kalinka-v* release in $REPO ..."
  json="$(fetch "$API?per_page=30")" || die "could not query releases for $REPO"
fi

# Parse the release JSON: print the tag on line 1, then one asset URL per line
# for each supported arch-independent (_all) deb; the server must be among them.
# The parser is written to a file (not piped via `python3 -`) so the JSON can be
# fed on stdin without colliding with the program source.
TMPDIR_DL=""
PARSER="$repair_dir/release.py"
APP_PARSER="$repair_dir/app.py"
cleanup() { rm -rf "$repair_dir" ${TMPDIR_DL:+"$TMPDIR_DL"}; }
trap cleanup EXIT

# Picks the newest non-draft/prerelease's <prefix>*<suffix> asset URL, if any.
cat > "$APP_PARSER" <<'PY'
import sys, json
prefix, suffix = sys.argv[1], sys.argv[2]
data = json.load(sys.stdin)
for r in (data if isinstance(data, list) else [data]):
    if r.get("draft") or r.get("prerelease"):
        continue
    for a in r.get("assets", []):
        name = a.get("name", "")
        if name.startswith(prefix) and name.endswith(suffix):
            if a["browser_download_url"].rsplit("/", 1)[-1] != name:
                sys.exit("app asset URL does not match its filename")
            print(a["browser_download_url"] + " " + (a.get("digest") or "-"))
            sys.exit(0)
PY
cat > "$PARSER" <<'PY'
import sys, json, re
data = json.load(sys.stdin)
rel = None
if isinstance(data, list):
    for r in data:                     # newest first; skip drafts/prereleases
        if r.get("draft") or r.get("prerelease"):
            continue
        if str(r.get("tag_name", "")).startswith("kalinka-v"):
            rel = r
            break
elif isinstance(data, dict) and data.get("assets") is not None:
    rel = data
if not rel or rel.get("draft") or rel.get("prerelease"):
    sys.stderr.write("no matching kalinka-v* release found\n")
    sys.exit(1)
tag = rel["tag_name"]
if not re.fullmatch(r"kalinka-v\d+\.\d+\.\d+", tag) or (sys.argv[1] and tag != sys.argv[1]):
    sys.exit("unexpected release tag " + tag)
assets = {a["name"]: a for a in rel.get("assets", [])}
if len(assets) != len(rel["assets"]):
    sys.exit("duplicate release asset")
urls = []
packages = set()
for name, asset in assets.items():
    if not name.endswith("_all.deb"):
        continue
    package, version, _ = name.split("_")
    if not re.fullmatch(r"kalinka-(server|plugin-[a-z0-9-]+)", package) or package in packages:
        sys.exit("unexpected or duplicate package " + package)
    if package != "kalinka-plugin-sdk" and version != tag.removeprefix("kalinka-v"):
        sys.exit("package version does not match release: " + name)
    if asset["browser_download_url"].rsplit("/", 1)[-1] != name:
        sys.exit("asset URL does not match " + name)
    packages.add(package)
    urls.append(asset["browser_download_url"] + " " + (asset.get("digest") or "-"))
if not any(n.startswith("kalinka-server_") and n.endswith("_all.deb")
           for n in assets):
    sys.stderr.write(
        "release %s has no arch-independent server package; it predates the "
        "platform-agnostic server — install it with an older installer\n"
        % rel.get("tag_name"))
    sys.exit(1)
if "kalinka-plugin-sdk" not in packages:
    sys.exit("release is missing kalinka-plugin-sdk")
print(tag)
for u in urls:
    print(u)
PY
parsed="$(printf '%s' "$json" | python3 "$PARSER" "${TAG:-}")" \
  || die "failed to parse release metadata"

TAG="$(printf '%s\n' "$parsed" | sed -n '1p')"
mapfile -t URLS < <(printf '%s\n' "$parsed" | sed '1d')
[ "${#URLS[@]}" -gt 0 ] || die "no installable .deb assets found for $TAG"

# --- resolve the packages released from the app repo ---------------------------
WEB_REPO="${KALINKA_WEB_REPO:-Kalinka-Player/KalinkaAI}"

WANT_DISPLAY="${KALINKA_DISPLAY:-}"
if [ -z "$WANT_DISPLAY" ]; then
  case "$(dpkg-query -W -f='${Status}' kalinka-kiosk 2>/dev/null || true)" in
    *" installed") WANT_DISPLAY=1 ;;
    *) WANT_DISPLAY=0 ;;
  esac
fi

app_json=""
if [ "${KALINKA_WEB:-1}" != "0" ] || [ "$WANT_DISPLAY" = "1" ]; then
  echo ">> Looking up the latest app packages in $WEB_REPO ..."
  app_json="$(fetch "https://api.github.com/repos/${WEB_REPO}/releases?per_page=30")" \
    || app_json=""
fi

app_asset() {  # app_asset <prefix> <suffix> -> URL of the newest such asset
  [ -n "$app_json" ] && printf '%s' "$app_json" | python3 "$APP_PARSER" "$1" "$2"
}

if [ "${KALINKA_WEB:-1}" != "0" ]; then
  if web_asset="$(app_asset kalinka-web_ _all.deb)" && [ -n "$web_asset" ]; then
    web_url="${web_asset% *}"
    URLS+=("$web_asset")
    echo "   found ${web_url##*/}"
  else
    echo ">> note: no kalinka-web package found in $WEB_REPO — installing without the" >&2
    echo "   browser player (set KALINKA_WEB=0 to silence, or install it later)." >&2
  fi
fi

kiosk_url=""
if [ "$WANT_DISPLAY" = "1" ]; then
  arch="$(dpkg --print-architecture 2>/dev/null || true)"
  if [ -n "$arch" ] \
     && kiosk_asset="$(app_asset kalinka-kiosk_ "_${arch}.deb")" && [ -n "$kiosk_asset" ]; then
    kiosk_url="${kiosk_asset% *}"
    URLS+=("$kiosk_asset")
    echo "   found ${kiosk_url##*/}"
  else
    echo ">> note: no kalinka-kiosk package for ${arch:-this machine} found in $WEB_REPO —" >&2
    echo "   installing without the now-playing display." >&2
  fi
fi

echo ">> Release: $TAG   packages: ${#URLS[@]}"

# --- download into a temp dir -------------------------------------------------
# 0755 (not mktemp's default 0700) so apt's sandbox user `_apt` can traverse in
# to read the local .deb files; otherwise apt warns and falls back to fetching
# unsandboxed as root.
TMPDIR_DL="$(mktemp -d)"
chmod 755 "$TMPDIR_DL"

# Leaves a verified deb in TMPDIR_DL, or dies.
fetch_deb() {  # fetch_deb "<url> <digest>" <package> <version> <architecture>
  local url="${1% *}" checksum="${1##* }" package="$2" version="$3" architecture="$4" name state
  name="${url##*/}"
  state="$(dpkg-query -W -f='${db:Status-Status} ${Version}' "$package" 2>/dev/null)" \
    || [ "$?" = 1 ] || die "cannot read the installed version of $package"
  case "$state" in
    ""|"not-installed "*|"config-files "*) ;;
    *) dpkg --compare-versions "$version" ge "${state#* }" \
         || die "refusing to downgrade $package from ${state#* } to $version. Wait for a compatible fix." ;;
  esac
  echo "   downloading $name"
  download "$url" "$TMPDIR_DL/$name" || die "could not download $name"
  [[ "$checksum" =~ ^sha256:[a-f0-9]{64}$ ]] && \
    [ "$(sha256sum "$TMPDIR_DL/$name" | cut -d' ' -f1)" = "${checksum#sha256:}" ] \
    || die "checksum missing or incorrect for $name"
  [ "$(dpkg-deb -f "$TMPDIR_DL/$name" Package)" = "$package" ] && \
    [ "$(dpkg-deb -f "$TMPDIR_DL/$name" Version)" = "$version" ] && \
    [ "$(dpkg-deb -f "$TMPDIR_DL/$name" Architecture)" = "$architecture" ] \
    || die "unexpected package control fields for $name"
}

debs=()
for asset in "${URLS[@]}"; do
  url="${asset% *}"
  name="${url##*/}"
  [[ "$name" =~ ^(kalinka-[a-z0-9-]+)_([0-9][0-9a-zA-Z.+~-]*)_([a-z0-9]+)\.deb$ ]] \
    || die "invalid package filename: $name"
  package="${BASH_REMATCH[1]}"
  fetch_deb "$asset" "$package" "${BASH_REMATCH[2]}" "${BASH_REMATCH[3]}"
  debs+=("$TMPDIR_DL/$name")
  if [ "$package" = kalinka-server ]; then server_deb="$TMPDIR_DL/$name"; fi
done
mapfile -t debs < <(printf '%s\n' "${debs[@]}" | LC_ALL=C sort)

if [ "$upgrading" = 1 ]; then
  $SUDO "$SYSTEM_PYTHON" -I "$repair_dir/repair.py" check-upgrade "${debs[@]}"
elif [ -e /var/lib/kalinka-repair/versions.json ]; then
  $SUDO "$SYSTEM_PYTHON" -I "$repair_dir/repair.py" check-floor "${debs[@]}"
fi

# --- install ------------------------------------------------------------------
# Wait for a held dpkg/apt lock (e.g. unattended-upgrades) instead of failing
# outright — this script also runs unattended from kalinka-upgrade.service.
APT_OPTS=(-o DPkg::Lock::Timeout=300)
# Recommends of the whole transaction would follow fpcalc's ffmpeg to Mesa and LLVM on a headless box.
APT_INSTALL=(apt-get "${APT_OPTS[@]}" install -y --no-install-recommends)

# Named, as the installs below take no recommends; each maps to what is lost without it.
declare -A EXTRAS=(
  [libchromaprint-tools]="AcoustID has no fpcalc to fingerprint tracks with"
  [smbclient]="SMB shares must be opened by name in Drives & shares"
  [cifs-utils]="SMB shares cannot be mounted in Drives & shares"
  [nfs-common]="NFS shares cannot be mounted under Configuration → Storage"
)

# Best-effort: every one of them serves an optional feature.
install_extras() {
  # Simulated alone, so one apt cannot install costs only itself and the lock is waited out once.
  local pkg found=()
  for pkg in "${!EXTRAS[@]}"; do
    apt-get -s install --no-install-recommends --no-upgrade "$pkg" >/dev/null 2>&1 && found+=("$pkg")
  done
  [ "${#found[@]}" -gt 0 ] || return 0
  echo ">> Installing what Kalinka's optional features use ..."
  # Auto-upgrade reruns this, and Kalinka leaves updating the operating system to its owner.
  $SUDO "${APT_INSTALL[@]}" --no-upgrade "${found[@]}" || true
}

report_missing_extras() {
  local pkg missing=()
  for pkg in "${!EXTRAS[@]}"; do
    case "$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)" in
      *" installed") ;;
      *) missing+=("$pkg")
         echo ">> note: $pkg could not be installed, so ${EXTRAS[$pkg]}." >&2 ;;
    esac
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    echo "   The rest of Kalinka works as it is. Add what is missing later with" >&2
    echo "   apt-get install --no-install-recommends ${missing[*]}" >&2
  fi
}

deb_package() { local name="${1##*/}"; printf '%s' "${name%%_*}"; }

deb_version() {  # deb_version <package>_<version>_<arch>.deb -> <version>
  local version="${1##*/}"
  version="${version#*_}"
  printf '%s' "${version%_*}"
}

deb_wanted() {  # deb_wanted <package>_<version>_<arch>.deb -> "installed <version>"
  printf 'installed %s' "$(deb_version "$1")"
}

dpkg_state() {  # dpkg_state <package> -> "<status> <version>", or nothing when dpkg has no record
  local state
  state="$(dpkg-query -W -f='${db:Status-Status} ${Version}' "$1" 2>/dev/null || true)"
  printf '%s' "${state% }"
}

apt_simulation() {  # apt_simulation <deb>... -> apt's report; fails where apt would refuse them
  # C keeps quoted apt lines in English; -y as below, the only way apt refuses a held package.
  LC_ALL=C apt-get -s -y install --no-install-recommends "$@" 2>&1
}

apt_removes() {  # apt_removes <package> < apt's report -> whether apt would remove <package>
  local line
  while IFS= read -r line; do
    case "$line" in
      "Remv $1 "* | "Remv $1:"*) return 0 ;;
    esac
  done
  return 1
}

apt_refusal() {  # apt_refusal <package> < apt's report -> its lines about <package>, else its first error
  local line mine=0 said=0 error=""
  while IFS= read -r line; do
    case "$line" in
      " $1 : "* | " $1:"*" : "*) mine=1 line="${line#* : }" ;;
      "  "*) ;;
      *) mine=0 ;;
    esac
    if [ "$mine" = 1 ]; then
      echo "   ${line#"${line%%[! ]*}"}"
      said=1
    elif [ -z "$error" ] && [[ $line == E:* || $line == Error:* ]]; then
      error="$line"
    fi
  done
  [ "$said" = 1 ] || [ -z "$error" ] || echo "   $error"
}

LEFT_OUT=()

# One plugin apt cannot install fails the whole bundle's install, as BlueZ did on Debian 12.
leave_out_unmet_plugins() {
  local deb package report rest_report state rest=() plugins=()
  for deb in "${debs[@]}"; do
    case "$(deb_package "$deb")" in
      kalinka-plugin-sdk) rest+=("$deb") ;;
      kalinka-plugin-*) plugins+=("$deb") ;;
      *) rest+=("$deb") ;;
    esac
  done
  apt_simulation "${rest[@]}" "${plugins[@]}" >/dev/null && return 0
  # Leaving plugins out cannot help a bundle apt refuses without them, and the install below says why.
  rest_report="$(apt_simulation "${rest[@]}")" || return 0
  for deb in "${plugins[@]}"; do
    report="$(apt_simulation "${rest[@]}" "$deb")" && continue
    package="$(deb_package "$deb")"
    echo ">> note: skipping $package, which apt cannot install here:" >&2
    apt_refusal "$package" <<< "$report" >&2
    state="$(dpkg_state "$package")"
    if [ "${state%% *}" = installed ]; then
      if apt_removes "$package" <<< "$rest_report"; then
        echo "   Its installed ${state#installed } is removed: apt cannot keep it beside the rest of the bundle." >&2
      else
        echo "   Its installed ${state#installed } stays, not upgraded to $(deb_version "$deb")." >&2
      fi
    fi
    LEFT_OUT+=("$package")
    rm -f "$deb"
  done
}

# Only a note: the server runs without a plugin the repair removed.
report_missing_debs() {
  local deb package wanted state missing=0
  for deb in "${debs[@]}"; do
    package="$(deb_package "$deb")"
    wanted="$(deb_wanted "$deb")"
    state="$(dpkg_state "$package")"
    [ "$state" = "$wanted" ] && continue
    echo ">> note: $package did not install: dpkg reports it as '${state:-unknown}', not '$wanted'." >&2
    missing=1
  done
  [ "$missing" = 0 ] || echo "   The server runs without what is missing; apt's output above says why." >&2
}

report_installed() {
  local deb package state
  # These come on release trains of their own, not in this download.
  for deb in "${debs[@]}" "${LEFT_OUT[@]}" kalinka-renderer kalinka-transcoder kalinka-supervisor; do
    package="$(deb_package "$deb")"
    state="$(dpkg_state "$package")"
    if [ "${state%% *}" = installed ]; then
      echo "   $package ${state#* }"
    fi
  done
}

if [ "${NO_APT_UPDATE:-0}" != "1" ]; then
  echo ">> apt-get update"
  $SUDO apt-get "${APT_OPTS[@]}" update
fi

leave_out_unmet_plugins
kept=()
for deb in "${debs[@]}"; do
  if [ -f "$deb" ]; then kept+=("$deb"); fi
done
debs=("${kept[@]}")

# An upgrade must clear the bundle simulation before any child installer
# changes this player. Reinstall has its own single, locked transaction above.
if [ "$upgrading" = 1 ]; then
  for package in "${LEFT_OUT[@]}"; do
    [[ "$(dpkg_state "$package")" != installed\ * ]] \
      || die "cannot upgrade without installed plugin $package. Check dependencies and holds."
  done
  APT_INSTALL+=(--no-remove)
  report="$(LC_ALL=C "${APT_INSTALL[@]}" -s "${debs[@]}" 2>&1)" \
    || die "upgrade simulation failed before installing any packages. $report"
  if grep -Eq '^(Remv|Purg) ' <<< "$report"; then
    die "refusing package removals during upgrade. $report"
  fi
fi

# Existing supervisor installations join this upgrade; ordinary servers stay unchanged.
if [ "${SKIP_SUPERVISOR:-0}" != 1 ] && \
   [ "$(dpkg-query -W -f='${db:Status-Status}' kalinka-supervisor 2>/dev/null || true)" = installed ]; then
  supervisor_script="$(installer_script install-supervisor.sh \
    "https://kalinkaplayer.com/install-supervisor.sh" \
    "${KALINKA_SUPERVISOR_INSTALLER:-}")"
  ALLOW_MISSING_RELEASE=1 bash "$supervisor_script"
fi

# --- renderer -----------------------------------------------------------------
# Ahead of the bundle, because a release can move the renderer protocol and a
# renderer speaks the version before its own as well as its own: new renderer
# with old server works, old renderer with new server may not. Going first
# means the box is never left in the pairing that does not.
#
# Best-effort either way: a platform with no renderer package still ends up
# with the server installed below.
install_renderer() {
  local script
  script="$(installer_script install-renderer.sh https://kalinkaplayer.com/install-renderer.sh \
    "${KALINKA_RENDERER_INSTALLER:-}")" || return
  KALINKA_REPO="$REPO" bash "$script"
}

if [ "${KALINKA_RENDERER:-1}" != "0" ]; then
  echo
  echo ">> Installing the renderer on this machine ..."
  renderer_status=0
  install_renderer || renderer_status=$?
  case "$renderer_status" in
    0) ;;
    69) # install-renderer.sh already explained the available playback options.
      echo ">> Continuing with the server install." >&2 ;;
    *)
      echo ">> note: the renderer could not be installed — the server install" >&2
      echo "   below still goes ahead, and the browser player plays audio in the" >&2
      echo "   browser. Install it later with scripts/install-renderer.sh, or set" >&2
      echo "   KALINKA_RENDERER=0 to skip this step." >&2 ;;
  esac
fi

# The bundle's postinst starts kalinka.service, which looks for fpcalc only then.
install_extras

echo ">> Installing ${#debs[@]} package(s) with apt ..."
# apt resolves install order among the bundle packages (server depends on the
# SDK) and pulls system dependencies from the configured repos. A leading ./ or
# absolute path tells apt these are local files, not repo package names.
$SUDO "$SYSTEM_PYTHON" -I "$repair_dir/repair.py" record-floor "${debs[@]}"
if ! $SUDO "${APT_INSTALL[@]}" "${debs[@]}"; then
  [ "$upgrading" = 0 ] || die "APT failed during upgrade. Check dpkg --audit before retrying."
  echo ">> apt-get install failed; falling back to dpkg -i + apt-get -f install"
  $SUDO dpkg -i "${debs[@]}" || true
  $SUDO "${APT_INSTALL[@]}" -f \
    || die "$TAG is not installed: apt could not repair the failed install. apt's output above says why."
fi

# The repair succeeds by removing what it cannot configure, and a failed upgrade keeps the old server.
server_wanted="$(deb_wanted "$server_deb")"
server_state="$(dpkg_state kalinka-server)"
[ "$server_state" = "$server_wanted" ] \
  || die "$TAG is not installed: dpkg reports kalinka-server as '${server_state:-unknown}', not '$server_wanted'. apt's output above says why."

# --- transcoder ---------------------------------------------------------------
# After the bundle and best-effort: the server plays without it whatever the
# outputs take as it is, and finds it by itself once it runs.
transcoder_status=0
install_transcoder() {
  local arch platform releases page=0 asset="" count name version
  arch="$(dpkg --print-architecture)"
  platform="${ID:-unknown}-${VERSION_ID:-unknown}"
  # 64-bit Raspberry Pi OS is Debian; the 32-bit one is not, and gets no transcoder.
  [ "$platform-$arch" != raspbian-13-arm64 ] || platform=debian-13
  # Other trains release more often, and can push its last release off the first page.
  while [ -z "$asset" ]; do
    page=$((page + 1))
    releases="$(fetch "$API?per_page=100&page=$page")" || return 1
    asset="$(printf '%s' "$releases" \
      | python3 "$APP_PARSER" kalinka-transcoder- ".$platform.$arch.deb")" || return 1
    count="$(printf '%s' "$releases" \
      | python3 -c 'import json, sys; print(len(json.load(sys.stdin)))')" || return 1
    [ -n "$asset" ] || [ "$count" -eq 100 ] || return 69
  done
  name="${asset% *}" name="${name##*/}"
  version="${name#kalinka-transcoder-}" version="${version%".$platform.$arch.deb"}"
  [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "invalid transcoder package $name"
  fetch_deb "$asset" kalinka-transcoder "$version" "$arch"
  $SUDO "${APT_INSTALL[@]}" --no-remove "$TMPDIR_DL/$name"
}

if [ "${KALINKA_TRANSCODER:-1}" != 0 ]; then
  echo
  echo ">> Installing the transcoder ..."
  # A subshell, so what it dies of ends only this step.
  ( install_transcoder ) || transcoder_status=$?
  case "$transcoder_status" in
    0) ;;
    69) echo ">> note: there is no transcoder package for this system." >&2 ;;
    *) echo ">> note: the transcoder could not be installed. Run this again to retry." >&2 ;;
  esac
  [ "$transcoder_status" = 0 ] \
    || echo "   Tracks your outputs cannot play as they are will be skipped." >&2
fi

# --- display driver -----------------------------------------------------------
# flutter-pi draws through KMS, which DietPi ships commented out beside a 16 MB GPU split.
BOOT_CONFIG=/boot/firmware/config.txt
KMS_OVERLAY='dtoverlay=vc4-kms-v3d([,[:blank:]].*)?'
KMS_OVERLAY_RE="^[[:blank:]]*$KMS_OVERLAY\$"

enable_display_driver() {
  $SUDO sed -Ei '/^[[:blank:]]*gpu_mem(_[0-9]+)?[[:blank:]]*=/d' "$BOOT_CONFIG"
  grep -Eq "$KMS_OVERLAY_RE" "$BOOT_CONFIG" && return 0
  $SUDO sed -Ei "0,/^[[:blank:]]*#[[:blank:]]*($KMS_OVERLAY)\$/s//\\1/" "$BOOT_CONFIG"
  grep -Eq "$KMS_OVERLAY_RE" "$BOOT_CONFIG" \
    || printf '\n[all]\ndtoverlay=vc4-kms-v3d,noaudio\n' | $SUDO tee -a "$BOOT_CONFIG" >/dev/null
}

BOOT_CONFIG_CHANGED=0
if [ -n "$kiosk_url" ] && [ -f "$BOOT_CONFIG" ]; then
  boot_config_before="$(cksum < "$BOOT_CONFIG")"
  enable_display_driver
  [ "$(cksum < "$BOOT_CONFIG")" = "$boot_config_before" ] || BOOT_CONFIG_CHANGED=1
fi

# --- report -------------------------------------------------------------------
echo
echo ">> Installed:"
report_installed
report_missing_extras
report_missing_debs

echo
echo ">> Done. $TAG installed."
if [ "$BOOT_CONFIG_CHANGED" = 1 ]; then
  echo "   The display driver was switched on in $BOOT_CONFIG: reboot for the display to start."
fi
