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
        )

    def command(self, name, contents, directory=None):
        path = (directory or self.bin) / name
        path.write_text(contents)
        path.chmod(0o755)

    def platform(self, distro, version):
        (self.root / "os-release").write_text(
            f'ID={distro}\nVERSION_ID="{version}"\n'
        )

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
    def test_ubuntu_before_2604_is_sent_to_the_flatpak_where_one_is_built(self):
        flatpak = f" — install the Flatpak instead: {FLATPAK_README}"
        for version in ["24.04", "22.04"]:
            for arch, says in [("amd64", flatpak), ("arm64", flatpak), ("armhf", "")]:
                with self.subTest(version=version, arch=arch):
                    self.platform("ubuntu", version)
                    self.env["DPKG_ARCH"] = arch
                    result = self.run_installer()
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(
                        result.stderr,
                        f"error: no renderer package for Ubuntu {version} "
                        f"(need 26.04 or newer){says}\n",
                    )
                    self.assertEqual(self.calls("requests"), [])

    @NEEDS_DPKG
    def test_ubuntu_2604_installs_its_own_deb(self):
        self.platform("ubuntu", "26.04")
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

    def test_a_deb_built_for_another_distro_is_refused_with_the_flatpak_as_well(self):
        self.platform("debian", "12")
        self.env["APT_FAILS"] = "1"
        flatpak = f"       Or install the Flatpak: {FLATPAK_README}\n"
        for arch, says in [("amd64", flatpak), ("armhf", "")]:
            with self.subTest(arch=arch):
                self.env["DPKG_ARCH"] = arch
                result = self.run_installer()
                self.assertEqual(result.returncode, 1, result.stderr)
                refusal = (
                    f"\nerror: kalinka-renderer-0.15.0.debian-13.{arch}.deb is built "
                    f"for another distro, and {RELEASE} ships no deb for debian-12,\n"
                    "       so apt cannot satisfy its library versions. Build a "
                    "package on this\n"
                    "       machine with 'make renderer-deb'.\n" + says
                )
                self.assertTrue(result.stderr.endswith(refusal), result.stderr)

    def test_no_dpkg_or_rpm_is_sent_to_the_flatpak_where_one_is_built(self):
        bare = self.root / "bare"
        bare.mkdir()
        self.command("id", "#!/bin/sh\necho 0\n", directory=bare)
        self.platform("arch", "")
        self.env["PATH"] = str(bare)
        flatpak = f" — install the Flatpak instead: {FLATPAK_README}"
        machines = [("x86_64", flatpak), ("aarch64", flatpak), ("riscv64", "")]
        for machine, says in machines:
            with self.subTest(machine=machine):
                self.command("uname", f"#!/bin/sh\necho {machine}\n", directory=bare)
                result = self.run_installer()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(
                    result.stderr, f"error: neither dpkg nor rpm found{says}\n"
                )


if __name__ == "__main__":
    unittest.main()
