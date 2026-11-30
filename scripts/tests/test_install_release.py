"""Run the bundle installer with local release fixtures and no system changes."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[1] / "install-release.sh"

# Folded, as dpkg-deb prints a field that spans lines.
BLUETOOTH_DEPENDS = (
    "kalinka-server, kalinka-plugin-sdk (>= 3.21), kalinka-plugin-sdk (<< 4),\n"
    " python3 (>= 3.11), bluez (>= 5.79), bluez-alsa-utils (>= 4.3.1),\n"
    " bluez-obexd (>= 5.79), dbus-daemon"
)
# What apt-cache policy names as each system's candidate.
DEBIAN_12 = {
    "python3": "3.11.2-1+b1",
    "bluez": "5.66-1+deb12u2",
    "bluez-alsa-utils": "4.0.0-2",
    "bluez-obexd": "5.66-1+deb12u2",
}
DEBIAN_13 = {
    "python3": "3.13.5-1",
    "bluez": "5.82-1.1",
    "bluez-alsa-utils": "4.3.1-3",
    "bluez-obexd": "5.82-1.1",
}
UBUNTU_2404 = {
    "python3": "3.12.3-0ubuntu2",
    "bluez": "5.72-0ubuntu5.4",
    "bluez-alsa-utils": "4.1.1-2",
    "bluez-obexd": "5.72-0ubuntu5.4",
}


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
            KALINKA_REINSTALL="0",
            SKIP_SUPERVISOR="1",
            NO_APT_UPDATE="1",
            GITHUB_TOKEN="",
            FAIL_BUNDLE="0",
            DPKG_LOCKED="0",
            REPAIR_REMOVES="",
            REPAIR_FAILS="0",
        )
        self.installed = {}
        self.offered = dict(UBUNTU_2404)
        self.installer = self.root / "install-release.sh"
        # Only redirect the OS identity file and the system's Python, which is
        # the real one unless a test stands one in; run the full installer unchanged.
        self.installer.write_text(
            INSTALLER.read_text()
            .replace("/etc/os-release", str(self.root / "os-release"))
            .replace("/usr/bin/python3", str(self.bin / "python3"))
        )
        self.platform("ubuntu", "24.04")
        self.command("id", "#!/bin/sh\necho 0\n")
        self.command(
            "dpkg-query",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
status = pathlib.Path(os.environ["FIXTURE"]) / "status.json"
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
with (root / "requests.jsonl").open("a") as log:
    log.write(json.dumps(url) + "\\n")
if "api.github.com" in url:
    if "/KalinkaAI/" in url:
        data = json.loads((root / "app.json").read_text())
    else:
        data = json.loads((root / "release.json").read_text())
        if "/tags/" in url:
            data = next(r for r in data if r["tag_name"] == url.rsplit("/", 1)[1])
    print(json.dumps(data))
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
with (root / "apt.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if "-s" in args:
    sys.exit(1)  # Optional OS packages are outside this fixture.
packages = [pathlib.Path(a) for a in args if a.endswith(".deb")]
assert all(p.is_file() for p in packages), packages
if packages and os.environ["FAIL_BUNDLE"] == "1":
    sys.exit(1)
if "-f" in args and os.environ["REPAIR_FAILS"] == "1":
    sys.exit(100)
status = root / "status.json"
states = json.loads(status.read_text())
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
if sys.argv[1] == "--compare-versions":
    os.execv("/usr/bin/dpkg", ["dpkg", *sys.argv[1:]])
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
        self.command(
            "dpkg-deb",
            f"""#!/usr/bin/env python3
import pathlib, sys
assert sys.argv[1] == "-f" and sys.argv[3:] == ["Depends"], sys.argv
if pathlib.Path(sys.argv[2]).name.startswith("kalinka-plugin-bluetooth_"):
    print({BLUETOOTH_DEPENDS!r})
""",
        )
        self.command(
            "apt-cache",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
offered = json.loads((pathlib.Path(os.environ["FIXTURE"]) / "offered.json").read_text())
assert sys.argv[1] == "policy" and len(sys.argv) == 3, sys.argv
package = sys.argv[2]
if package in offered:
    # apt words the policy in the system's language, here German, unless asked in C.
    c = os.environ.get("LC_ALL") == "C"
    print(f"{package}:")
    print("  Installed: (none)" if c else "  Installiert: (keine)")
    candidate = offered[package] or ("(none)" if c else "(keine)")
    print(f"  {'Candidate' if c else 'Installationskandidat'}: {candidate}")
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
                {"name": name, "browser_download_url": f"https://example.test/{name}"}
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
        (self.root / "offered.json").write_text(json.dumps(self.offered))
        return subprocess.run(
            ["bash", "-s", "--", *args]
            if piped
            else ["bash", str(self.installer), *args],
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

    def test_an_older_candidate_leaves_the_plugin_out_of_a_single_apt_install(self):
        self.offered = dict(DEBIAN_13, **{"bluez-alsa-utils": "4.0.0"})
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assert_one_apt_install(result)
        self.assertEqual(
            self.skipped(result),
            [
                ">> note: skipping kalinka-plugin-bluetooth, as it needs "
                "bluez-alsa-utils (>= 4.3.1) but apt offers 4.0.0."
            ],
        )
        self.assertIn(">> Installing 4 package(s) with apt ...", result.stdout)
        self.assertIn(">> Done. kalinka-v5.17.0 installed.", result.stdout)

    def test_bookworm_installs_without_bluetooth_and_with_no_fallback(self):
        """Its Python 3.11 runs the server, and its BlueZ is older than the plugin's."""
        self.platform("debian", "12")
        self.python(3, 11, 2)
        self.offered = DEBIAN_12
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assert_one_apt_install(result)
        self.assertEqual(
            self.skipped(result),
            [
                ">> note: skipping kalinka-plugin-bluetooth, as it needs "
                "bluez (>= 5.79) but apt offers 5.66-1+deb12u2; "
                "bluez-alsa-utils (>= 4.3.1) but apt offers 4.0.0-2; "
                "bluez-obexd (>= 5.79) but apt offers 5.66-1+deb12u2."
            ],
        )
        self.assertIn("kalinka-v5.17.0 installed", result.stdout)
        self.assertNotIn("stays, not upgraded", result.stderr)

    def test_a_left_out_plugin_already_installed_is_said_to_stay_as_it_was(self):
        self.offered = DEBIAN_12
        self.installed = {"kalinka-plugin-bluetooth": "installed 5.16.0"}
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assertIn(
            "   Its installed 5.16.0 stays, not upgraded to 5.17.0.\n", result.stderr
        )

    def test_ubuntu_2404_leaves_bluetooth_out_by_the_same_rule(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.web], left_out=[self.bluetooth])
        self.assert_one_apt_install(result)
        [note] = self.skipped(result)
        self.assertIn("bluez-alsa-utils (>= 4.3.1) but apt offers 4.1.1-2", note)
        self.assertIn("kalinka-v5.17.0 installed", result.stdout)

    def test_candidates_that_meet_every_floor_keep_bluetooth(self):
        """Whatever /etc/os-release names, here Ubuntu 24.04. dbus-daemon has no
        candidate, but no version of it is asked for."""
        floors = {
            "python3": "3.11",
            "bluez": "5.79",
            "bluez-alsa-utils": "4.3.1",
            "bluez-obexd": "5.79",
        }
        for name, offered in [("debian-13", DEBIAN_13), ("floors", floors)]:
            with self.subTest(name):
                self.offered = offered
                result = self.run_installer()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_packages(self.base_names + [self.bluetooth, self.web])
                self.assert_one_apt_install(result)
                self.assertEqual(self.skipped(result), [])

    def test_a_versioned_dependency_without_a_candidate_leaves_the_plugin_out(self):
        """apt has no candidate before its first update, or where no source has it."""
        for case, offered in [
            ("unknown to apt", {k: v for k, v in DEBIAN_13.items() if k != "bluez"}),
            ("no candidate", dict(DEBIAN_13, bluez=None)),
        ]:
            with self.subTest(case):
                self.offered = offered
                result = self.run_installer()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_packages(
                    self.base_names + [self.web], left_out=[self.bluetooth]
                )
                self.assertEqual(
                    self.skipped(result),
                    [
                        ">> note: skipping kalinka-plugin-bluetooth, as it needs "
                        "bluez (>= 5.79) but apt offers none."
                    ],
                )

    def test_the_bundles_sdk_counts_not_the_installed_one(self):
        """On an upgrade apt's candidate for the SDK is the older one installed."""
        self.offered = dict(DEBIAN_13, **{"kalinka-plugin-sdk": "3.20.0"})
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_packages(self.base_names + [self.bluetooth, self.web])
        self.assertEqual(self.skipped(result), [])

    def test_the_report_lists_each_package_of_the_bundle_with_its_version(self):
        self.offered = DEBIAN_13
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

    def test_old_bundles_work_with_latest_and_each_supported_version_spelling(self):
        self.release = self.asset_release("kalinka-v5.17.0", self.base_names)
        self.feed()
        for args in [(), ("5.17.0",), ("v5.17.0",), ("kalinka-v5.17.0",)]:
            with self.subTest(args=args):
                result = self.run_installer(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_packages(self.base_names + [self.web])
                self.assertNotIn("skipping the Bluetooth plugin", result.stderr)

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
        """dpkg -i waits for no lock, and a repair with nothing unpacked succeeds."""
        self.installed = {
            "kalinka-server": "installed 5.16.0",
            "kalinka-plugin-sdk": "installed 3.20.0",
        }
        self.env.update(FAIL_BUNDLE="1", DPKG_LOCKED="1")
        result = self.run_installer()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(any("-f" in call for call in self.calls("apt")))
        self.assertIn(
            "error: kalinka-v5.17.0 is not installed: dpkg reports kalinka-server "
            "as 'installed 5.16.0', not 'installed 5.17.0'.",
            result.stderr,
        )
        self.assertNotIn(">> Done", result.stdout)

    def test_another_package_the_repair_removes_is_named_and_the_server_runs(self):
        """apt offers all the plugin asks for, and still refuses it over a conflict."""
        self.platform("debian", "13")
        self.offered = DEBIAN_13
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

    def test_a_package_left_at_its_older_version_is_named(self):
        self.installed = {
            name.split("_")[0]: f"installed {name.split('_')[1]}"
            for name in self.base_names
        }
        self.installed["kalinka-web"] = "installed 0.24.0"
        self.env.update(FAIL_BUNDLE="1", DPKG_LOCKED="1")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            ">> note: kalinka-web did not install: dpkg reports it as "
            "'installed 0.24.0', not 'installed 0.25.0'.",
            result.stderr,
        )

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
                    "on Debian 13, or Ubuntu 24.04:\n"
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
        self.offered = DEBIAN_13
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
