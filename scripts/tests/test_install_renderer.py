"""Run the renderer installer with local release fixtures and no system changes."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[1] / "install-renderer.sh"
BASH = shutil.which("bash")
DPKG = shutil.which("dpkg")
FLATPAK_README = (
    "https://github.com/Kalinka-Player/KalinkaPlayer/blob/main/"
    "packages/kalinka-renderer/flatpak/README.md"
)
RELEASE = "kalinka-renderer-v0.15.0"
NEEDS_DPKG = unittest.skipUnless(
    DPKG, "the installer compares Ubuntu versions with dpkg"
)


class RendererInstallerTests(unittest.TestCase):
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
            KALINKA_SUPERVISOR="0",
            KALINKA_REINSTALL="0",
            NO_APT_UPDATE="1",
            GITHUB_TOKEN="",
            APT_FAILS="0",
            DPKG_ARCH="amd64",
        )
        self.installer = self.root / "install-renderer.sh"
        self.installer.write_text(
            INSTALLER.read_text().replace(
                "/etc/os-release", str(self.root / "os-release")
            )
        )
        self.command("id", "#!/bin/sh\necho 0\n")
        self.command(
            "dpkg",
            '#!/bin/sh\n[ "$1" = --print-architecture ] '
            '&& { echo "$DPKG_ARCH"; exit 0; }\n'
            f'exec {DPKG} "$@"\n',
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
    print((root / "release.json").read_text())
else:
    pathlib.Path(args[args.index("-o") + 1]).write_text(url)
""",
        )
        self.command(
            "apt-get",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ["FIXTURE"])
with (root / "apt.jsonl").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(100 if os.environ["APT_FAILS"] == "1" else 0)
""",
        )
        self.command(
            "dpkg-deb",
            '#!/bin/sh\ncase "$3" in Package) echo kalinka-renderer;; '
            "Version) echo 0.15.0;; esac\n",
        )
        self.command("dpkg-query", "#!/bin/sh\nexit 1\n")
        self.publish(
            "kalinka-renderer-0.15.0.debian-13.amd64.deb",
            "kalinka-renderer-0.15.0.debian-13.armhf.deb",
            "kalinka-renderer-0.15.0.ubuntu-26.04.amd64.deb",
            "kalinka-renderer-aarch64.flatpak",
        )

    def command(self, name, contents, directory=None):
        path = (directory or self.bin) / name
        path.write_text(contents)
        path.chmod(0o755)

    def platform(self, distro, version):
        (self.root / "os-release").write_text(f'ID={distro}\nVERSION_ID="{version}"\n')

    def publish(self, *names):
        (self.root / "release.json").write_text(
            json.dumps(
                [
                    {
                        "tag_name": RELEASE,
                        "assets": [
                            {
                                "name": name,
                                "browser_download_url": f"https://example.test/{name}",
                            }
                            for name in names
                        ],
                    }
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

    def run_installer(self):
        for log in self.root.glob("*.jsonl"):
            log.unlink()
        return subprocess.run(
            [BASH, str(self.installer)],
            env=self.env,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )

    @NEEDS_DPKG
    def test_older_ubuntu_offers_only_a_bundle_in_the_selected_release(self):
        self.platform("ubuntu", "24.04")
        for arch in ["amd64", "arm64", "armhf"]:
            with self.subTest(arch=arch):
                self.env["DPKG_ARCH"] = arch
                result = self.run_installer()
                self.assertEqual(result.returncode, 69, result.stderr)
                self.assertEqual(self.calls("apt"), [])
                if arch == "arm64":
                    self.assertIn(
                        "https://example.test/kalinka-renderer-aarch64.flatpak",
                        result.stderr,
                    )
                    self.assertIn(FLATPAK_README, result.stderr)
                else:
                    bundle_arch = {"amd64": "x86_64"}.get(arch, arch)
                    self.assertIn(
                        f"This release has no Flatpak for {bundle_arch}, "
                        "only for aarch64.",
                        result.stderr,
                    )
                    self.assertIn("browser player", result.stderr)
                    self.assertNotIn(FLATPAK_README, result.stderr)

    @NEEDS_DPKG
    def test_older_ubuntu_on_amd64_is_offered_the_x86_64_bundle(self):
        self.platform("ubuntu", "24.04")
        self.publish(
            "kalinka-renderer-0.15.0.ubuntu-26.04.amd64.deb",
            "kalinka-renderer-x86_64.flatpak",
            "kalinka-renderer-aarch64.flatpak",
        )
        result = self.run_installer()
        self.assertEqual(result.returncode, 69, result.stderr)
        self.assertIn(
            "Download the renderer Flatpak: "
            "https://example.test/kalinka-renderer-x86_64.flatpak",
            result.stderr,
        )
        self.assertIn(FLATPAK_README, result.stderr)
        self.assertNotIn("aarch64", result.stderr)
        self.assertEqual(self.calls("apt"), [])

    @NEEDS_DPKG
    def test_a_release_without_bundles_says_it_has_none(self):
        self.platform("ubuntu", "24.04")
        self.publish("kalinka-renderer-0.15.0.ubuntu-26.04.amd64.deb")
        result = self.run_installer()
        self.assertEqual(result.returncode, 69, result.stderr)
        self.assertIn(
            "This release has no Flatpak for x86_64. Use the browser player",
            result.stderr,
        )
        self.assertNotIn(FLATPAK_README, result.stderr)

    @NEEDS_DPKG
    def test_older_ubuntu_with_a_supervisor_asked_for_hears_of_the_bundle(self):
        self.platform("ubuntu", "24.04")
        self.env["KALINKA_SUPERVISOR"] = "1"
        self.env["DPKG_ARCH"] = "arm64"
        result = self.run_installer()
        self.assertEqual(result.returncode, 69, result.stderr)
        self.assertNotIn("Debian-based systems only", result.stderr)
        self.assertIn(
            "https://example.test/kalinka-renderer-aarch64.flatpak", result.stderr
        )
        self.assertIn("The supervisor was not installed either", result.stderr)
        self.assertEqual(self.calls("apt"), [])

    @NEEDS_DPKG
    def test_ubuntu_2604_installs_only_its_native_package(self):
        self.platform("ubuntu", "26.04")
        self.publish(
            "kalinka-renderer-0.15.0.ubuntu-26.04.amd64.deb",
            "kalinka-renderer-x86_64.flatpak",
        )
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = [
            Path(a).name
            for call in self.calls("apt")
            for a in call
            if a.endswith(".deb")
        ]
        self.assertEqual(installed, ["kalinka-renderer-0.15.0.ubuntu-26.04.amd64.deb"])
        self.assertIn(f">> Done. {RELEASE} installed.", result.stdout)
        self.assertFalse(
            any(url.endswith(".flatpak") for url in self.calls("requests"))
        )
        self.assertNotIn("Flatpak", result.stdout + result.stderr)

    @NEEDS_DPKG
    def test_debian_before_13_is_refused_before_any_download_or_apt(self):
        self.publish(
            "kalinka-renderer-0.15.0.debian-13.amd64.deb",
            "kalinka-renderer-0.15.0.debian-13.arm64.deb",
            "kalinka-renderer-0.15.0.raspbian-13.armhf.deb",
            "kalinka-renderer-aarch64.flatpak",
        )
        for distro in ["debian", "raspbian"]:
            for arch in ["arm64", "armhf", "amd64"]:
                with self.subTest(distro=distro, arch=arch):
                    self.platform(distro, "12")
                    self.env["DPKG_ARCH"] = arch
                    result = self.run_installer()
                    self.assertEqual(result.returncode, 69, result.stderr)
                    self.assertEqual(self.calls("apt"), [])
                    self.assertFalse(
                        any(url.endswith(".deb") for url in self.calls("requests"))
                    )
                    self.assertIn(
                        f">> {RELEASE} has no compatible native renderer for "
                        f"{distro}-12 ({arch}).",
                        result.stderr,
                    )
                    self.assertNotIn("no deb built for", result.stderr)
                    if arch == "arm64":
                        self.assertIn(
                            "Download the renderer Flatpak: "
                            "https://example.test/kalinka-renderer-aarch64.flatpak",
                            result.stderr,
                        )
                        self.assertIn(FLATPAK_README, result.stderr)
                    else:
                        bundle_arch = {"amd64": "x86_64"}.get(arch, arch)
                        self.assertIn(
                            f"This release has no Flatpak for {bundle_arch}, "
                            "only for aarch64. Use the browser player",
                            result.stderr,
                        )

    @NEEDS_DPKG
    def test_debian_13_and_testing_install_their_native_package(self):
        self.publish(
            "kalinka-renderer-0.15.0.debian-13.amd64.deb",
            "kalinka-renderer-0.15.0.raspbian-13.armhf.deb",
            "kalinka-renderer-aarch64.flatpak",
        )
        for distro, version, arch, deb in [
            ("debian", "13", "amd64", "debian-13.amd64"),
            ("debian", "", "amd64", "debian-13.amd64"),
            ("raspbian", "13", "armhf", "raspbian-13.armhf"),
        ]:
            with self.subTest(distro=distro, version=version):
                self.platform(distro, version)
                self.env["DPKG_ARCH"] = arch
                result = self.run_installer()
                self.assertEqual(result.returncode, 0, result.stderr)
                installed = [
                    Path(a).name
                    for call in self.calls("apt")
                    for a in call
                    if a.endswith(".deb")
                ]
                self.assertEqual(installed, [f"kalinka-renderer-0.15.0.{deb}.deb"])
                self.assertIn(f">> Done. {RELEASE} installed.", result.stdout)

    def test_incompatible_deb_offers_an_existing_bundle(self):
        self.platform("linuxmint", "22")
        self.env["APT_FAILS"] = "1"
        self.publish("renderer.debian-13.amd64.deb", "kalinka-renderer-x86_64.flatpak")
        result = self.run_installer()
        self.assertEqual(result.returncode, 69, result.stderr)
        self.assertNotEqual(self.calls("apt"), [])
        self.assertIn("this release has no deb built for linuxmint-22", result.stderr)
        self.assertIn(
            "https://example.test/kalinka-renderer-x86_64.flatpak", result.stderr
        )

    def test_no_dpkg_or_rpm_checks_the_release_for_the_machine(self):
        bare = self.root / "bare"
        bare.mkdir()
        for name in ("id", "curl"):
            (bare / name).symlink_to(self.bin / name)
        for name in ("python3", "mktemp", "cat", "sed", "rm"):
            (bare / name).symlink_to(shutil.which(name))
        self.platform("arch", "")
        self.env["PATH"] = str(bare)
        for arch in ["aarch64", "x86_64", "riscv64"]:
            with self.subTest(arch=arch):
                self.command("uname", f"#!/bin/sh\necho {arch}\n", directory=bare)
                result = self.run_installer()
                self.assertEqual(result.returncode, 69, result.stderr)
                self.assertEqual(FLATPAK_README in result.stderr, arch == "aarch64")


if __name__ == "__main__":
    unittest.main()
