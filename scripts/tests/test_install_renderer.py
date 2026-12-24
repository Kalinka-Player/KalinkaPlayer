"""Run the renderer installer with local release fixtures and no system changes."""

import hashlib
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
            RELEASES_FAIL="0",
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
assert ("-H" in args) == (url.startswith("https://api.github.com/") and bool(os.getenv("GITHUB_TOKEN")))
with (root / "requests.jsonl").open("a") as log:
    log.write(json.dumps(url) + "\\n")
if "api.github.com" in url:
    if os.environ["RELEASES_FAIL"] == "1":
        sys.exit(22)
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
            'Architecture) echo "$DPKG_ARCH";; Version) echo 0.15.0;; esac\n',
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
                                "digest": "sha256:"
                                + hashlib.sha256(
                                    f"https://example.test/{name}".encode()
                                ).hexdigest(),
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

    @NEEDS_DPKG
    def test_corrupt_or_mislabelled_renderer_never_reaches_apt(self):
        self.platform("debian", "13")
        path = self.root / "release.json"
        data = json.loads(path.read_text())
        for problem in ("wrong-package", "bad-checksum"):
            with self.subTest(problem=problem):
                if problem == "wrong-package":
                    self.command("dpkg-deb", "#!/bin/sh\necho unrelated\n")
                else:
                    data[0]["assets"][0]["digest"] = "sha256:" + "0" * 64
                    path.write_text(json.dumps(data))
                result = self.run_installer()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    "checksum" if problem == "bad-checksum" else "does not match",
                    result.stderr,
                )
                self.assertEqual(self.calls("apt"), [])

    @NEEDS_DPKG
    def test_refuses_a_renderer_older_than_the_installed_one(self):
        self.platform("debian", "13")
        self.command("dpkg-query", "#!/bin/sh\necho 0.16.0\n")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to downgrade", result.stderr)
        self.assertEqual(self.calls("apt"), [])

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
    def test_older_debian_and_raspbian_hand_off_without_apt(self):
        for distro, arch, offered in [
            ("debian", "arm64", "https://example.test/kalinka-renderer-aarch64.flatpak"),
            ("debian", "amd64", "no Flatpak for x86_64, only for aarch64."),
            ("raspbian", "armhf", "no Flatpak for armhf, only for aarch64."),
        ]:
            with self.subTest(distro=distro, arch=arch):
                self.platform(distro, "12")
                self.env["DPKG_ARCH"] = arch
                result = self.run_installer()
                self.assertEqual(result.returncode, 69, result.stderr)
                self.assertIn(
                    f"no compatible native renderer for {distro}-12 ({arch})",
                    result.stderr,
                )
                self.assertIn(offered, result.stderr)
                self.assertEqual(self.calls("apt"), [])
                self.assertFalse(
                    any(url.endswith(".deb") for url in self.calls("requests"))
                )

    @NEEDS_DPKG
    def test_debian_13_and_testing_install_the_debian_13_deb(self):
        self.env["GITHUB_TOKEN"] = "test-only"
        for version in ["13", ""]:
            with self.subTest(version=version or "testing"):
                self.platform("debian", version)
                result = self.run_installer()
                self.assertEqual(result.returncode, 0, result.stderr)
                installed = [
                    Path(a).name
                    for call in self.calls("apt")
                    for a in call
                    if a.endswith(".deb")
                ]
                self.assertEqual(
                    installed, ["kalinka-renderer-0.15.0.debian-13.amd64.deb"]
                )

    @NEEDS_DPKG
    def test_older_systems_hand_off_before_checking_the_supervisor(self):
        self.env["KALINKA_SUPERVISOR"] = "1"
        for distro, version in [("ubuntu", "24.04"), ("debian", "12")]:
            for arch in ["arm64", "armhf"]:
                with self.subTest(distro=distro, arch=arch):
                    self.platform(distro, version)
                    self.env["DPKG_ARCH"] = arch
                    result = self.run_installer()
                    self.assertEqual(result.returncode, 69, result.stderr)
                    self.assertNotIn("error:", result.stderr)
                    self.assertIn(
                        "The supervisor was not installed either.", result.stderr
                    )

    @NEEDS_DPKG
    def test_older_systems_hand_off_when_the_release_cannot_be_read(self):
        self.env["RELEASES_FAIL"] = "1"
        for distro, version in [("ubuntu", "24.04"), ("debian", "12")]:
            with self.subTest(distro=distro):
                self.platform(distro, version)
                result = self.run_installer()
                self.assertEqual(result.returncode, 69, result.stderr)
                self.assertIn("could not query releases", result.stderr)
                self.assertIn(FLATPAK_README, result.stderr)

    def test_native_platform_fails_when_the_release_cannot_be_read(self):
        self.platform("debian", "13")
        self.env["RELEASES_FAIL"] = "1"
        result = self.run_installer()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("could not query releases", result.stderr)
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

    def test_incompatible_deb_offers_an_existing_bundle(self):
        # A derivative has no floor of its own, so apt finds out.
        self.platform("linuxmint", "22")
        self.env["APT_FAILS"] = "1"
        self.publish("renderer.debian-13.amd64.deb", "kalinka-renderer-x86_64.flatpak")
        result = self.run_installer()
        self.assertEqual(result.returncode, 69, result.stderr)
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
