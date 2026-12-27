"""Run the bundle installer with local release fixtures and no system changes."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[1] / "install-release.sh"

BLUETOOTH = "kalinka-plugin-bluetooth"
# What each system's apt says of the Bluetooth plugin it refuses, under LC_ALL=C.
BOOKWORM_REFUSAL = [
    "Depends: bluez (>= 5.79) but it is not going to be installed",
    "Depends: bluez-alsa-utils (>= 4.3.1) but it is not going to be installed",
    "Depends: bluez-obexd (>= 5.79) but it is not going to be installed",
]
UBUNTU_2404_REFUSAL = [
    "Depends: bluez (>= 5.79) but 5.72-0ubuntu5.4 is to be installed",
    "Depends: bluez-alsa-utils (>= 4.3.1) but it is not going to be installed",
    "Depends: bluez-obexd (>= 5.79) but 5.72-0ubuntu5.4 is to be installed",
]
SKIPPED = f">> note: skipping {BLUETOOTH}, which apt cannot install here:\n"


class ReleaseInstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = dict(
            os.environ,
            PATH=f"{self.bin}:{os.environ['PATH']}",
            FIXTURE=str(self.root),
            KALINKA_REPO="Kalinka-Player/KalinkaPlayer",
            KALINKA_WEB_REPO="Kalinka-Player/KalinkaAI",
            KALINKA_WEB="1",
            KALINKA_DISPLAY="0",
            KALINKA_RENDERER="0",
            KALINKA_TRANSCODER="0",
            KALINKA_REINSTALL="0",
            SKIP_SUPERVISOR="1",
            NO_APT_UPDATE="1",
            GITHUB_TOKEN="",
            FAIL_BUNDLE="0",
            DPKG_LOCKED="0",
            REPAIR_REMOVES="",
            REPAIR_FAILS="0",
            HELD="",
            APT_REMOVES="",
        )
        self.installed = {}
        self.refused = {BLUETOOTH: UBUNTU_2404_REFUSAL}
        self.installer = self.root / "install-release.sh"
        # Keep the host's OS identity, Python path and repair inventory out of fixtures.
        self.installer.write_text(
            INSTALLER.read_text()
            .replace("/etc/os-release", str(self.root / "os-release"))
            .replace("/usr/bin/python3", str(self.bin / "python3"))
            .replace("/var/lib/kalinka-repair", str(self.root / "repair"))
            .replace("/var/lib/kalinka/server_id", str(self.root / "server_id"))
        )
        self.platform("ubuntu", "24.04")
        self.command("id", "#!/bin/sh\necho 0\n")
        self.command(
            "dpkg-deb",
            """#!/bin/sh
file=${2##*/}
case "$3" in
    Package) echo "${file%%_*}" ;;
    Version) rest=${file#*_}; echo "${rest%_*}" ;;
    Architecture) echo all ;;
esac
""",
        )
        self.command(
            "dpkg-query",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
status = pathlib.Path(os.environ["FIXTURE"]) / "status.json"
if sys.argv[1] == "-W" and len(sys.argv) == 3:
    for name, state in json.loads(status.read_text()).items():
        word, version = state.split()
        abbrev = "hi " if name in os.environ["HELD"].split() else "ii "
        print(f"{name}\\t{abbrev}\\t{version}\\tall")
    sys.exit(0)
state = json.loads(status.read_text()).get(sys.argv[-1])
formats = ("-f=${db:Status-Status}", "-f=${db:Status-Status} ${Version}")
if state is None or sys.argv[1] != "-W" or sys.argv[2] not in formats:
    sys.exit(1)
print(state if sys.argv[2] == formats[1] else state.split()[0], end="")
""",
        )
        self.command(
            "curl",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ["FIXTURE"])
args = sys.argv[1:]
url = next(a for a in args if a.startswith("https://"))
assert ("-H" in args) == (url.startswith("https://api.github.com/") and bool(os.getenv("GITHUB_TOKEN")))
with (root / "requests.jsonl").open("a") as log:
    log.write(json.dumps(url) + "\\n")
if "api.github.com" in url:
    if "/KalinkaAI/" in url:
        data = json.loads((root / "app.json").read_text())
    else:
        data = json.loads((root / "release.json").read_text())
        if "&page=" in url:
            page = int(url.rsplit("=", 1)[1])
            data = data[100 * (page - 1):100 * page]
        if "/tags/" in url:
            data = next(r for r in data if r["tag_name"] == url.rsplit("/", 1)[1])
    print(json.dumps(data))
elif url == "https://example.test/custom-installer":
    pathlib.Path(args[args.index("-o") + 1]).write_text((root / "custom.sh").read_text())
else:
    pathlib.Path(args[args.index("-o") + 1]).write_text(url)
""",
        )
        self.command(
            "apt-get",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ["FIXTURE"])
args = sys.argv[1:]
packages = [pathlib.Path(a) for a in args if a.endswith(".deb")]
assert all(p.is_file() for p in packages), packages
names = [p.name.split("_")[0] for p in packages]
refused = json.loads((root / "refused.json").read_text())
broken = [name for name in names if name in refused]
# apt refuses to change a held package only under -y.
held = [n for n in names if n in os.environ["HELD"].split() and "-y" in args]
states = json.loads((root / "status.json").read_text())
# What apt removes when the bundle comes without it.
removes = [
    p for p in os.environ["APT_REMOVES"].split() if p in states and p not in names
]
if "-s" in args:
    if not packages:
        sys.exit(1)  # Optional OS packages are outside this fixture.
    # A simulation takes no lock and installs nothing, so it goes in a log of its own.
    with (root / "simulations.jsonl").open("a") as log:
        log.write(json.dumps(names) + "\\n")
    if held:
        print("The following held packages will be changed:")
        print("  " + " ".join(held))
        print("E: Held packages were changed and -y was used without "
              "--allow-change-held-packages.")
        sys.exit(100)
    if not broken:
        for package in removes:
            print(f"Remv {package} [{states[package].split()[1]}]")
        sys.exit(0)
    # apt words its report in the system's language, here German, unless asked in C.
    say = print if os.environ.get("LC_ALL") == "C" else (
        lambda line: print(line.replace("Depends:", "Hängt ab von:")))
    say("The following packages have unmet dependencies:")
    errors = []
    for name in broken:
        reasons = [line for line in refused[name] if not line.startswith("E: ")]
        errors += [line for line in refused[name] if line.startswith("E: ")]
        for i, reason in enumerate(reasons):
            say((f" {name} : " if i == 0 else " " * (len(name) + 4)) + reason)
    unresolved = "E: Unable to correct problems, you have held broken packages."
    for error in errors or [unresolved]:
        say(error)
    sys.exit(100)
with (root / "apt.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if packages and (broken or held or os.environ["FAIL_BUNDLE"] == "1"):
    sys.exit(100)
if "-f" in args and os.environ["REPAIR_FAILS"] == "1":
    sys.exit(100)
status = root / "status.json"
if packages:
    for package in removes:
        del states[package]
for package, version, _ in (p.name.split("_") for p in packages):
    states[package] = f"installed {version}"
if "-f" in args:
    # What dpkg -i left unconfigured is configured, or removed where it cannot be.
    removed = os.environ["REPAIR_REMOVES"].split()
    for package, state in list(states.items()):
        status_word, version = state.split()
        if status_word == "unpacked":
            fixed = "config-files" if package in removed else "installed"
            states[package] = f"{fixed} {version}"
status.write_text(json.dumps(states))
""",
        )
        self.command(
            "dpkg",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
if sys.argv[1] == "--audit":
    sys.exit(0)
if sys.argv[1] == "--compare-versions":
    sys.exit(0 if tuple(map(int,sys.argv[2].split("."))) >= tuple(map(int,sys.argv[4].split("."))) else 1)
root = pathlib.Path(os.environ["FIXTURE"])
with (root / "dpkg.jsonl").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ["DPKG_LOCKED"] == "1":
    sys.exit(2)
status = root / "status.json"
states = json.loads(status.read_text())
debs = [pathlib.Path(a).name for a in sys.argv[1:] if a.endswith(".deb")]
for package, version, _ in (name.split("_") for name in debs):
    states[package] = f"unpacked {version}"
status.write_text(json.dumps(states))
""",
        )
        self.base_names = [
            "kalinka-server_5.17.0_all.deb",
            "kalinka-plugin-sdk_3.21.0_all.deb",
            "kalinka-plugin-localfiles_5.17.0_all.deb",
        ]
        self.bluetooth = "kalinka-plugin-bluetooth_5.17.0_all.deb"
        self.web = "kalinka-web_0.25.0_all.deb"
        self.release = self.asset_release(
            "kalinka-v5.17.0", self.base_names + [self.bluetooth]
        )
        self.feed()
        (self.root / "app.json").write_text(
            json.dumps([self.asset_release("app-v0.25.0", [self.web])])
        )

    def command(self, name, contents):
        path = self.bin / name
        path.write_text(contents)
        path.chmod(0o755)

    def platform(self, distro, version):
        (self.root / "os-release").write_text(
            f'ID={distro}\nVERSION_ID="{version}"\nID_LIKE=debian\n'
        )

    @staticmethod
    def asset_release(tag, names):
        return {
            "tag_name": tag,
            "assets": [
                {
                    "name": name,
                    "browser_download_url": f"https://example.test/{name}",
                    "digest": "sha256:"
                    + hashlib.sha256(
                        f"https://example.test/{name}".encode()
                    ).hexdigest(),
                }
                for name in names
            ],
        }

    def feed(self):
        (self.root / "release.json").write_text(
            json.dumps(
                [
                    {"tag_name": "kalinka-v99.0.0", "draft": True},
                    {"tag_name": "kalinka-v98.0.0", "prerelease": True},
                    {"tag_name": "kalinka-renderer-v0.13.0"},
                    self.release,
                ]
            )
        )

    def calls(self, name):
        log = self.root / f"{name}.jsonl"
        return (
            [json.loads(line) for line in log.read_text().splitlines()]
            if log.exists()
            else []
        )

    def python(self, *version, directory=None):
        """python3 is the real one, but says it is *version* to the code it runs.

        It stands in for the system's Python unless *directory* puts it elsewhere.
        """
        path = (directory or self.bin) / "python3"
        path.write_text(
            f"""#!{sys.executable}
import runpy, sys
sys.version_info = {(*version, "final", 0)!r}
if sys.argv[1] == "-I":
    del sys.argv[1]
if sys.argv[1] == "-c":
    code, sys.argv = sys.argv[2], ["-c", *sys.argv[3:]]
    exec(code, {{"__name__": "__main__"}})
else:
    sys.argv = sys.argv[1:]
    runpy.run_path(sys.argv[0], run_name="__main__")
""",
        )
        path.chmod(0o755)

    def run_installer(self, *args, piped=False):
        for log in self.root.glob("*.jsonl"):
            log.unlink()
        (self.root / "status.json").write_text(json.dumps(self.installed))
        (self.root / "refused.json").write_text(json.dumps(self.refused))
        return subprocess.run(
            (
                ["bash", "-s", "--", *args]
                if piped
                else ["bash", str(self.installer), *args]
            ),
            input=self.installer.read_text() if piped else None,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def assert_packages(self, names, left_out=()):
        downloaded = {
            url.rsplit("/", 1)[1]
            for url in self.calls("requests")
            if url.endswith(".deb")
        }
        installed = {
            Path(a).name
            for call in self.calls("apt")
            for a in call
            if a.endswith(".deb")
        }
        self.assertEqual(downloaded, set(names) | set(left_out))
        self.assertEqual(installed, set(names))

    @staticmethod
    def installed_report(result):
        lines = result.stdout.split(">> Installed:\n", 1)[1].splitlines()
        return lines[: lines.index("")]

    def assert_one_apt_install(self, result):
        bundle_installs = [
            call for call in self.calls("apt") if any(a.endswith(".deb") for a in call)
        ]
        self.assertEqual(len(bundle_installs), 1, bundle_installs)
        self.assertNotIn("falling back", result.stdout)
        self.assertEqual(self.calls("dpkg"), [])
        self.assertNotIn("did not install", result.stderr)

    @staticmethod
    def skipped(result):
        return [line for line in result.stderr.splitlines() if "skipping" in line]

    @staticmethod
    def quoted(*reasons):
        return SKIPPED + "".join(f"   {reason}\n" for reason in reasons)

    def test_a_plugin_apt_refuses_is_left_out_of_a_single_apt_install(self):
        reason = "Depends: bluez-alsa-utils (>= 4.3.1) but 4.0.0 is to be installed"
        self.refused = {BLUETOOTH: [reason]}
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assert_one_apt_install(result)
        self.assertEqual(len(self.skipped(result)), 1, result.stderr)
        self.assertIn(self.quoted(reason), result.stderr)
        self.assertIn(">> Installing 4 package(s) with apt ...", result.stdout)
        self.assertIn(">> Done. kalinka-v5.17.0 installed.", result.stdout)

    def test_bookworm_installs_without_bluetooth_and_with_no_fallback(self):
        """Its Python 3.11 runs the server, and its BlueZ is older than the plugin's."""
        self.platform("debian", "12")
        self.python(3, 11, 2)
        self.refused = {BLUETOOTH: BOOKWORM_REFUSAL}
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assert_one_apt_install(result)
        self.assertIn(self.quoted(*BOOKWORM_REFUSAL), result.stderr)
        self.assertIn("kalinka-v5.17.0 installed", result.stdout)
        self.assertNotIn("stays, not upgraded", result.stderr)

    def test_a_left_out_plugin_already_installed_is_said_to_stay_as_it_was(self):
        self.installed = {BLUETOOTH: "installed 5.16.0"}
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assertIn(
            "   Its installed 5.16.0 stays, not upgraded to 5.17.0.\n", result.stderr
        )
        self.assertIn(
            "   kalinka-plugin-bluetooth 5.16.0", self.installed_report(result)
        )

    def test_a_left_out_plugin_the_rest_of_the_bundle_removes_is_said_to_go(self):
        """An installed plugin the new SDK no longer satisfies does not stay."""
        self.installed = {BLUETOOTH: "installed 5.16.0"}
        self.env["APT_REMOVES"] = BLUETOOTH
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assert_one_apt_install(result)
        self.assertIn(
            "   Its installed 5.16.0 is removed: apt cannot keep it beside the rest "
            "of the bundle.\n",
            result.stderr,
        )
        self.assertNotIn("stays, not upgraded", result.stderr)

    def test_a_held_plugin_is_left_out_rather_than_changed_by_the_fallback(self):
        """The install's -y makes apt refuse what its simulation must refuse too."""
        self.refused = {}
        self.installed = {BLUETOOTH: "installed 5.16.0"}
        self.env["HELD"] = BLUETOOTH
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assert_one_apt_install(result)
        self.assertIn(
            self.quoted(
                "E: Held packages were changed and -y was used without "
                "--allow-change-held-packages."
            )
            + "   Its installed 5.16.0 stays, not upgraded to 5.17.0.\n",
            result.stderr,
        )

    def test_ubuntu_2404_leaves_bluetooth_out_by_the_same_rule(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assert_one_apt_install(result)
        self.assertIn(self.quoted(*UBUNTU_2404_REFUSAL), result.stderr)
        self.assertIn("kalinka-v5.17.0 installed", result.stdout)

    def test_a_bundle_apt_accepts_is_installed_whole_after_one_simulation(self):
        """apt judges it, so a dependency met only through a Provides or an
        alternative keeps the plugin, whatever /etc/os-release names."""
        self.refused = {}
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.bluetooth, self.web])
        self.assert_one_apt_install(result)
        self.assertEqual(self.skipped(result), [])
        self.assertEqual(len(self.calls("simulations")), 1)

    def test_whatever_apt_refuses_a_plugin_for_is_quoted_from_it(self):
        for case, reasons in [
            ("no candidate", ["Depends: libfoo but it is not installable"]),
            ("breaks", ["Breaks: bluez (<< 5.79) but 5.66-1 is to be installed"]),
            ("pre-depends", ["PreDepends: dpkg (>= 1.22) but 1.21 is to be installed"]),
            (
                "alternatives",
                [
                    "Depends: bluez-alsa-utils (>= 4.3.1) but 4.0.0 is to be "
                    "installed or",
                    "bluealsa (>= 4.3.1) but it is not installable",
                ],
            ),
            ("no line of its own", ["E: Invalid archive signature"]),
        ]:
            with self.subTest(case):
                self.refused = {BLUETOOTH: reasons}
                result = self.run_installer()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_packages(
                    self.base_names + [self.web], left_out=[self.bluetooth]
                )
                self.assert_one_apt_install(result)
                self.assertIn(self.quoted(*reasons), result.stderr)

    def test_each_plugin_is_judged_beside_the_rest_of_the_bundle(self):
        """A plugin depends on the SDK and the server, which only the bundle brings."""
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        rest = ["kalinka-plugin-sdk", "kalinka-server", "kalinka-web"]
        self.assertEqual(
            self.calls("simulations"),
            [
                [*rest, BLUETOOTH, "kalinka-plugin-localfiles"],
                rest,
                [*rest, BLUETOOTH],
                [*rest, "kalinka-plugin-localfiles"],
            ],
        )

    def test_no_plugin_is_left_out_where_apt_refuses_the_rest_too(self):
        """Leaving the plugin out would not save the install; apt says why it fails."""
        self.refused = {
            BLUETOOTH: BOOKWORM_REFUSAL,
            "kalinka-server": ["Depends: python3-venv but it is not installable"],
        }
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.skipped(result), [])
        self.assertEqual(len(self.calls("simulations")), 2)
        self.assertIn(
            self.bluetooth,
            {Path(a).name for call in self.calls("apt") for a in call},
        )
        self.assertIn("falling back", result.stdout)

    def test_the_report_lists_each_package_of_the_bundle_with_its_version(self):
        self.refused = {}
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(
            self.installed_report(result),
            [
                "   kalinka-server 5.17.0",
                "   kalinka-plugin-sdk 3.21.0",
                "   kalinka-plugin-localfiles 5.17.0",
                "   kalinka-plugin-bluetooth 5.17.0",
                "   kalinka-web 0.25.0",
            ],
        )

    def test_the_report_on_ubuntu_2404_leaves_out_the_skipped_bluetooth_plugin(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(
            self.installed_report(result),
            [
                "   kalinka-server 5.17.0",
                "   kalinka-plugin-sdk 3.21.0",
                "   kalinka-plugin-localfiles 5.17.0",
                "   kalinka-web 0.25.0",
            ],
        )

    def test_the_report_lists_the_renderer_and_the_supervisor(self):
        self.installed = {
            "kalinka-renderer": "installed 0.13.0",
            "kalinka-supervisor": "installed 1.4.0",
        }
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.installed_report(result)
        self.assertIn("   kalinka-renderer 0.13.0", report)
        self.assertIn("   kalinka-supervisor 1.4.0", report)

    def publish_transcoder(self, *names):
        self.env["KALINKA_TRANSCODER"] = "1"
        self.platform("debian", "13")
        # The transcoder's debs are named by distribution, which the stubs do not know.
        for command, answer in {
            "dpkg-deb": """case "$2:$3" in
    *kalinka-transcoder-*:Package) echo kalinka-transcoder; exit ;;
    *kalinka-transcoder-*:Version) echo 0.1.0; exit ;;
    *kalinka-transcoder-*:Architecture) echo arm64; exit ;;
esac""",
            "dpkg": '[ "$1" != --print-architecture ] || { echo arm64; exit; }',
            "apt-get": """case "$*" in
    *kalinka-transcoder-*) echo "$*" >> "$FIXTURE/transcoder-apt"; exit "$TRANSCODER_APT" ;;
esac""",
        }.items():
            (self.bin / command).rename(self.bin / f"bundle-{command}")
            self.command(
                command,
                f'#!/bin/sh\n{answer}\nexec "{self.bin}/bundle-{command}" "$@"\n',
            )
        self.env["TRANSCODER_APT"] = "0"
        releases = json.loads((self.root / "release.json").read_text())
        releases.append(self.asset_release("kalinka-transcoder-v0.1.0", names))
        (self.root / "release.json").write_text(json.dumps(releases))

    def transcoder_installs(self):
        log = self.root / "transcoder-apt"
        return log.read_text().splitlines() if log.exists() else []

    TRANSCODERS = (
        "kalinka-transcoder-0.1.0.debian-13.amd64.deb",
        "kalinka-transcoder-0.1.0.debian-13.arm64.deb",
        "kalinka-transcoder-0.1.0.ubuntu-26.04.arm64.deb",
    )

    def test_the_transcoder_built_for_this_system_is_installed(self):
        self.publish_transcoder(*self.TRANSCODERS)
        for distro in ("debian", "raspbian"):
            for request in ((), ("5.17.0",)):
                with self.subTest(distro=distro, request=request):
                    self.platform(distro, "13")
                    (self.root / "transcoder-apt").unlink(missing_ok=True)
                    result = self.run_installer(*request)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    (install,) = self.transcoder_installs()
                    self.assertTrue(install.endswith(self.TRANSCODERS[1]), install)
                    self.assertNotIn("transcoder", result.stderr)

    def test_upgrade_adds_the_first_transcoder_by_default(self):
        self.installed = {
            "kalinka-server": "installed 5.27.0",
            "kalinka-plugin-sdk": "installed 3.29.0",
            "kalinka-plugin-localfiles": "installed 5.27.0",
        }
        self.release = self.asset_release(
            "kalinka-v5.28.0",
            [
                "kalinka-server_5.28.0_all.deb",
                "kalinka-plugin-sdk_3.30.0_all.deb",
                "kalinka-plugin-localfiles_5.28.0_all.deb",
            ],
        )
        self.feed()
        self.publish_transcoder(*self.TRANSCODERS)
        self.env.pop("KALINKA_TRANSCODER")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kalinka-v5.28.0 installed", result.stdout)
        (install,) = self.transcoder_installs()
        self.assertTrue(install.endswith(self.TRANSCODERS[1]), install)

    def test_a_transcoder_released_long_ago_is_still_found(self):
        self.publish_transcoder(*self.TRANSCODERS)
        releases = json.loads((self.root / "release.json").read_text())
        newer = [self.asset_release(f"kalinka-image-v1.0.{n}", ()) for n in range(100)]
        releases[-1:-1] = newer
        (self.root / "release.json").write_text(json.dumps(releases))
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.transcoder_installs()), 1)

    def test_a_system_with_no_transcoder_package_still_gets_the_server(self):
        self.publish_transcoder(self.TRANSCODERS[2])
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.transcoder_installs(), [])
        self.assertIn("no transcoder package for this system", result.stderr)
        self.assertIn("Done. kalinka-v5.17.0 installed", result.stdout)

    def test_a_transcoder_that_does_not_install_costs_only_itself(self):
        self.publish_transcoder(*self.TRANSCODERS)
        release = (self.root / "release.json").read_text()
        for broken, apt_status in ((False, "100"), (True, "0")):
            with self.subTest(checksum_broken=broken):
                releases = json.loads(release)
                if broken:
                    releases[-1]["assets"][1]["digest"] = "sha256:" + "0" * 64
                (self.root / "release.json").write_text(json.dumps(releases))
                self.env["TRANSCODER_APT"] = apt_status
                (self.root / "transcoder-apt").unlink(missing_ok=True)
                result = self.run_installer()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(self.transcoder_installs()), 0 if broken else 1)
                self.assertIn("the transcoder could not be installed", result.stderr)
                self.assertIn("Done. kalinka-v5.17.0 installed", result.stdout)

    def test_ubuntu_2404_honours_an_override_and_continues_after_no_package(self):
        self.env["KALINKA_RENDERER"] = "1"
        self.env["KALINKA_RENDERER_INSTALLER"] = "https://example.test/custom-installer"
        (self.root / "install-renderer.sh").write_text("exit 1\n")
        (self.root / "custom.sh").write_text(
            "echo custom-renderer-installer >&2\nexit 69\n"
        )
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("custom-renderer-installer", result.stderr)
        self.assertIn("Continuing with the server install", result.stderr)
        self.assertNotIn("Install it later", result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])

    def test_an_installed_supervisor_is_upgraded_by_an_override_installer(self):
        self.env["GITHUB_TOKEN"] = "test-only"
        self.env["SKIP_SUPERVISOR"] = "0"
        self.env["KALINKA_SUPERVISOR_INSTALLER"] = (
            "https://example.test/custom-installer"
        )
        self.installed = {"kalinka-supervisor": "installed 1.4.0"}
        (self.root / "install-supervisor.sh").write_text("exit 1\n")
        (self.root / "custom.sh").write_text("echo custom-supervisor-installer >&2\n")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("custom-supervisor-installer", result.stderr)

    def test_other_platforms_run_the_renderer_installer(self):
        self.env["KALINKA_RENDERER"] = "1"
        (self.root / "install-renderer.sh").write_text(
            "echo '>> the renderer installer ran'\n"
        )
        for distro, version in [("ubuntu", "26.04"), ("debian", "13")]:
            with self.subTest(distro=distro, version=version):
                self.platform(distro, version)
                result = self.run_installer()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    ">> Installing the renderer on this machine ...\n"
                    ">> the renderer installer ran\n",
                    result.stdout,
                )
                self.assertNotIn("the renderer could not be installed", result.stderr)
                self.assertNotIn("no renderer package for Ubuntu", result.stderr)

    def test_installed_player_cannot_downgrade_even_by_tag(self):
        for package, version in [
            ("kalinka-server", "5.18.0"),
            ("kalinka-plugin-sdk", "4.0.0"),
            ("kalinka-web", "0.26.0"),
        ]:
            for args in [(), ("5.17.0",)]:
                with self.subTest(package=package, args=args):
                    self.installed = {package: f"installed {version}"}
                    result = self.run_installer(*args)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("refusing to downgrade " + package, result.stderr)
                    self.assertEqual(self.calls("apt"), [])

    def test_unsafe_release_does_not_run_a_child_installer(self):
        for problem in (
            "draft",
            "prerelease",
            "duplicate",
            "checksum",
            "missing-sdk",
            "wrong-url",
        ):
            with self.subTest(problem=problem):
                self.release = self.asset_release("kalinka-v5.17.0", self.base_names)
                assets = self.release["assets"]
                if problem == "duplicate":
                    assets.append(assets[0])
                elif problem == "missing-sdk":
                    assets.pop(1)
                elif problem == "checksum":
                    assets[0]["digest"] = "sha256:" + "0" * 64
                elif problem == "wrong-url":
                    assets[0].update(
                        browser_download_url=assets[1]["browser_download_url"],
                        digest=assets[1]["digest"],
                    )
                else:
                    self.release[problem] = True
                self.feed()
                result = self.run_installer("5.17.0")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls("apt"), [])

    def test_uncertain_core_state_cannot_enable_fresh_install_fallback(self):
        for state in ("unpacked", "half-configured", "missing", "unreadable"):
            with self.subTest(state=state):
                if state == "missing":
                    self.installed = {}
                    (self.root / "server_id").touch()
                elif state == "unreadable":
                    (self.root / "server_id").unlink()
                    self.command("dpkg-query", "#!/bin/sh\nexit 2\n")
                else:
                    self.installed = {"kalinka-server": f"{state} 5.17.0"}
                result = self.run_installer()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls("requests"), [])
                self.assertEqual(self.calls("dpkg"), [])
                self.assertEqual(self.calls("apt"), [])

    def test_upgrade_rejects_an_omitted_installed_plugin(self):
        self.installed = {
            "kalinka-server": "installed 5.16.0",
            "kalinka-plugin-upnp": "installed 5.16.0",
        }
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("release omits installed plugins", result.stderr)
        self.assertIn("kalinka-plugin-upnp", result.stderr)
        self.assertEqual(self.calls("apt"), [])

    def test_ordinary_upgrade_records_floor_before_apt_can_start_core(self):
        self.installed = {"kalinka-server": "installed 5.16.0"}
        self.env["FAIL_BUNDLE"] = "1"
        result = self.run_installer()
        self.assertIn("APT failed during upgrade", result.stderr)
        saved = self.root / "repair" / "versions.json"
        self.assertEqual(json.loads(saved.read_text())["kalinka-server"], "5.17.0")
        self.release = self.asset_release(
            "kalinka-v5.16.0", ["kalinka-server_5.16.0_all.deb", self.base_names[1]]
        )
        self.feed()
        self.env["FAIL_BUNDLE"] = "0"
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to downgrade kalinka-server", result.stderr)
        self.assertEqual(self.calls("apt"), [])

    def test_upgrade_checks_the_recorded_floor_even_if_dpkg_is_older(self):
        self.installed = {"kalinka-server": "installed 5.16.0"}
        record = self.root / "repair" / "inventory.json"
        record.parent.mkdir()
        for version, message in (
            ("5.18.0", "downgrade"),
            ("5.17.0", "published bytes changed"),
        ):
            with self.subTest(version=version):
                record.write_text(
                    json.dumps(
                        {"packages": {"kalinka-server": [version, "all", "0" * 64]}}
                    )
                )
                result = self.run_installer()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.calls("apt"), [])

    def test_old_bundles_work_with_latest_and_each_supported_version_spelling(self):
        self.release = self.asset_release("kalinka-v5.17.0", self.base_names)
        self.feed()
        for args in [(), ("5.17.0",), ("v5.17.0",), ("kalinka-v5.17.0",)]:
            with self.subTest(args=args):
                result = self.run_installer(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_packages(self.base_names + [self.web])
                self.assertEqual(self.skipped(result), [])

    def test_explicit_version_also_excludes_bluetooth(self):
        result = self.run_installer("5.17.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])

    def test_piped_installer_supports_current_and_old_bundles(self):
        for names in [self.base_names + [self.bluetooth], self.base_names]:
            with self.subTest(names=names):
                self.release = self.asset_release("kalinka-v5.17.0", names)
                self.feed()
                result = self.run_installer("5.17.0", piped=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_packages(
                    self.base_names + [self.web],
                    left_out=[n for n in names if n == self.bluetooth],
                )

    def test_repair_fallback_cannot_reintroduce_bluetooth(self):
        self.env["FAIL_BUNDLE"] = "1"
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        names = self.base_names + [self.web]
        self.assert_packages(names, left_out=[self.bluetooth])
        self.assertEqual(
            {
                Path(a).name
                for call in self.calls("dpkg")
                for a in call
                if a.endswith(".deb")
            },
            set(names),
        )
        self.assertTrue(any("-f" in call for call in self.calls("apt")))
        self.assertNotIn("did not install", result.stderr)

    def test_a_repair_that_removes_the_server_fails_the_install(self):
        self.env.update(
            FAIL_BUNDLE="1", REPAIR_REMOVES="kalinka-server kalinka-plugin-localfiles"
        )
        result = self.run_installer()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(any("-f" in call for call in self.calls("apt")))
        self.assertIn(
            "error: kalinka-v5.17.0 is not installed: dpkg reports kalinka-server "
            "as 'config-files 5.17.0', not 'installed 5.17.0'.",
            result.stderr,
        )
        self.assertNotIn(">> Done", result.stdout)

    def test_a_repair_that_fails_fails_the_install_and_says_so(self):
        self.env.update(FAIL_BUNDLE="1", REPAIR_FAILS="1")
        result = self.run_installer()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(
            "error: kalinka-v5.17.0 is not installed: apt could not repair the failed "
            "install. apt's output above says why.",
            result.stderr,
        )
        self.assertNotIn(">> Done", result.stdout)

    def test_an_upgrade_that_leaves_the_previous_server_fails_the_install(self):
        """An APT failure after simulation must not fall back to unlocked dpkg."""
        self.installed = {
            "kalinka-server": "installed 5.16.0",
            "kalinka-plugin-sdk": "installed 3.20.0",
        }
        self.env.update(FAIL_BUNDLE="1", DPKG_LOCKED="1")
        result = self.run_installer()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.calls("dpkg"), [])
        self.assertFalse(any("-f" in call for call in self.calls("apt")))
        self.assertIn("APT failed during upgrade", result.stderr)
        self.assertNotIn(">> Done", result.stdout)

    def test_refused_upgrade_never_runs_child_installers(self):
        self.env.update(SKIP_SUPERVISOR="0", KALINKA_RENDERER="1")
        for script in ("install-supervisor.sh", "install-renderer.sh"):
            (self.root / script).write_text("echo ran-child >&2\n")
        self.installed = {
            "kalinka-server": "installed 5.16.0",
            "kalinka-supervisor": "installed 1.4.0",
        }
        for case in ("conflict", "held", "removal"):
            with self.subTest(case=case):
                self.env.update(HELD="", APT_REMOVES="")
                self.refused = {}
                if case == "conflict":
                    self.refused["kalinka-server"] = ["Depends: missing"]
                elif case == "held":
                    self.installed[BLUETOOTH] = "installed 5.16.0"
                    self.env["HELD"] = BLUETOOTH
                else:
                    self.env["APT_REMOVES"] = "kalinka-supervisor"
                result = self.run_installer()
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("ran-child", result.stderr)
                self.assertEqual(self.calls("apt"), [])
                self.assertEqual(self.calls("dpkg"), [])

    def test_another_package_the_repair_removes_is_named_and_the_server_runs(self):
        """apt's simulation accepts the plugin, and its install can still fail."""
        self.platform("debian", "13")
        self.refused = {}
        self.env.update(FAIL_BUNDLE="1", REPAIR_REMOVES="kalinka-plugin-bluetooth")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(">> Done. kalinka-v5.17.0 installed.", result.stdout)
        notes = [
            line for line in result.stderr.splitlines() if "did not install" in line
        ]
        self.assertEqual(
            notes,
            [
                ">> note: kalinka-plugin-bluetooth did not install: dpkg reports it "
                "as 'config-files 5.17.0', not 'installed 5.17.0'."
            ],
        )
        self.assertIn("The server runs without what is missing", result.stderr)
        self.assertCountEqual(
            self.installed_report(result),
            [
                "   kalinka-server 5.17.0",
                "   kalinka-plugin-sdk 3.21.0",
                "   kalinka-plugin-localfiles 5.17.0",
                "   kalinka-web 0.25.0",
            ],
        )

    def test_failed_web_upgrade_cannot_succeed_when_core_is_current(self):
        self.installed = {
            name.split("_")[0]: f"installed {name.split('_')[1]}"
            for name in self.base_names
        }
        self.installed["kalinka-web"] = "installed 0.24.0"
        self.env.update(FAIL_BUNDLE="1", DPKG_LOCKED="1")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("APT failed during upgrade", result.stderr)
        self.assertIn("--no-remove", self.calls("apt")[0])
        self.assertEqual(self.calls("dpkg"), [])

    def test_a_python_older_than_the_servers_is_refused_before_any_lookup(self):
        for name, version in [
            ("Debian GNU/Linux 11 (bullseye)", (3, 9, 2)),
            ("Ubuntu 22.04.5 LTS", (3, 10, 12)),
        ]:
            with self.subTest(name=name):
                (self.root / "os-release").write_text(f'PRETTY_NAME="{name}"\n')
                self.python(*version)
                result = self.run_installer()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(
                    "error: Kalinka needs Python 3.11 or newer, and "
                    f"{name} has Python {'.'.join(map(str, version))}.\n"
                    "  It installs on Debian 13, Raspberry Pi OS (64-bit) or DietPi "
                    "on Debian 13, or Ubuntu 26.04:\n"
                    "  https://github.com/Kalinka-Player/KalinkaPlayer/blob/main/"
                    "docs/installation.md#d-install-with-one-command\n",
                    result.stderr,
                )
                self.assertNotIn(">> Looking up", result.stdout)
                self.assertEqual(self.calls("requests"), [])
                self.assertEqual(self.calls("apt"), [])

    def test_an_unnamed_system_is_refused_by_its_python_without_an_inherited_name(
        self,
    ):
        (self.root / "os-release").unlink()
        self.env.update(PRETTY_NAME="Ubuntu 24.04.3 LTS")
        self.python(3, 10, 12)
        result = self.run_installer()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("and this system has Python 3.10.12.", result.stderr)
        self.assertEqual(self.calls("requests"), [])

    def test_a_python_that_does_not_run_is_not_called_too_old(self):
        self.command("python3", "#!/bin/sh\nexit 1\n")
        result = self.run_installer()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(
            f"error: {self.bin / 'python3'} does not run, and the server needs it",
            result.stderr,
        )
        self.assertNotIn("Python 3.11 or newer", result.stderr)
        self.assertEqual(self.calls("requests"), [])

    def test_an_older_python_first_on_path_is_not_the_systems(self):
        """A virtual environment or pyenv on PATH is not what apt installs against."""
        self.platform("debian", "13")
        self.refused = {}
        self.python(3, 13, 5)
        user_bin = self.root / "user-bin"
        user_bin.mkdir()
        self.python(3, 10, 12, directory=user_bin)
        self.env["PATH"] = f"{user_bin}:{self.env['PATH']}"
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.bluetooth, self.web])

    def test_still_rejects_unsupported_bundles_without_the_all_server(self):
        self.release = self.asset_release(
            "kalinka-v5.17.0", ["kalinka-server_5.17.0_amd64.deb", self.bluetooth]
        )
        self.feed()
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no arch-independent server package", result.stderr)
        self.assertEqual(self.calls("apt"), [])
        self.assertEqual(self.calls("dpkg"), [])


if __name__ == "__main__":
    unittest.main()
