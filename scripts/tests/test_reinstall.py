"""Exercise the self-contained installer without running host package/service commands."""

import hashlib
import io
import json
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

INSTALLER = Path(__file__).parents[1] / "install-release.sh"


def repair_module():
    code = (
        INSTALLER.read_text()
        .split("<<'REPAIR_PY'\n", 1)[1]
        .split("\nREPAIR_PY\n", 1)[0]
    )
    module = types.ModuleType("repair")
    exec(compile(code, str(INSTALLER), "exec"), module.__dict__)
    return module


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.r = repair_module()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.deb = self.root / "server.deb"
        self.deb.write_bytes(b"staged")
        self.name = "kalinka-server"
        self.plan = {
            self.name: ["1", "all", "2", "all", hashlib.sha256(b"staged").hexdigest()]
        }
        self.actions = (
            "VERSION 3\nAPT::Secret=hidden\n\n"
            f"kalinka-server 1 all none < 2 all none {self.deb}\n"
            "kalinka-server 1 all none < 2 all none **CONFIGURE**\n"
        )

    def test_hook_checks_every_action_before_the_stop(self):
        self.r.verify_actions(io.StringIO(self.actions), self.plan)
        for bad in (
            self.actions.replace("VERSION 3", "VERSION 2"),
            self.actions.replace("1 all", "0 all"),
            self.actions.replace("2 all", "3 all"),
            self.actions.replace("2 all", "2 amd64"),
            self.actions.replace(str(self.deb), "**ERROR**"),
            self.actions.replace(str(self.deb), "**REMOVE**"),
            self.actions.splitlines(keepends=True)[0],
            self.actions.rsplit("kalinka-server", 1)[0],
            self.actions + "foo 1 all none < 2 all none **CONFIGURE**\n",
            self.actions + self.actions.splitlines(keepends=True)[-1],
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.r.verify_actions(io.StringIO(bad), self.plan)
        self.deb.write_bytes(b"modified")
        with self.assertRaises(SystemExit):
            self.r.verify_actions(io.StringIO(self.actions), self.plan)

    def test_equal_version_reinstall_and_new_dependency(self):
        dependency = self.root / "lib.deb"
        dependency.write_bytes(b"library")
        self.plan[self.name][0] = "2"
        self.plan["lib"] = ["-", "-", "1", "amd64", self.r.digest(dependency)]
        actions = self.actions.replace("1 all none <", "2 all none =")
        actions += f"lib - - none < 1 amd64 none {dependency}\nlib - - none < 1 amd64 none **CONFIGURE**\n"
        self.r.verify_actions(io.StringIO(actions), self.plan)

    def test_resolver_rejects_removal_interpreter_and_unplanned_packages(self):
        base = "Inst kalinka-server [1] (2 local-deb [all])\nConf kalinka-server (2 local-deb [all])\n"
        expected = {self.name: ["2", "all"]}
        self.assertEqual(self.r.parse_plan(base, expected, set()), expected)
        for line in (
            "Remv kalinka-plugin-localfiles [1]",
            "Inst python3.19-minimal (3.19.0 Debian [amd64])",
            "Inst python3 [3.11] (3.12 Debian [amd64])",
            "Inst kalinka-supervisor [1] (2 Debian [amd64])",
            "Inst held [1] (2 Debian [amd64])",
            "Conf unrelated (1 Debian [all])",
            "Inst broken",
            "Inst lib [2] (1 Debian [amd64])",
            "Inst kalinka-server [1] (2 local-deb [all])",
        ):
            with self.subTest(line=line), self.assertRaises(SystemExit):
                self.r.parse_plan(base + line + "\n", expected, {"held"})
        with self.assertRaises(SystemExit):
            self.r.parse_plan("", expected, set())

    def test_selected_membership_is_independent_of_the_running_server(self):
        installed = {
            "kalinka-server",
            "kalinka-plugin-localfiles",
            "kalinka-plugin-custom",
            "kalinka-supervisor",
            "kalinka-renderer",
        }
        expected = {
            "kalinka-server",
            "kalinka-plugin-sdk",
            "kalinka-plugin-localfiles",
            "kalinka-renderer",
        }
        self.assertEqual(self.r.members(installed, {}, set()), expected)
        prior = {"kalinka-plugin-jamendo": [], "kalinka-plugin-upnp": []}
        self.assertEqual(
            self.r.members(installed, prior, {"kalinka-plugin-upnp"}),
            expected | {"kalinka-plugin-jamendo"},
        )

    def test_inventory_distinguishes_holds_removals_and_interrupted_packages(self):
        report = (
            "kalinka-server\tii \t5.26.1\tall\n"
            "kalinka-web\thi \t0.33.1\tall\n"
            "kalinka-plugin-upnp\trc \t5.26.0\tall"
        )
        with patch.object(self.r, "output", return_value=report):
            installed, held, removed = self.r.inventory()
            self.assertEqual(installed[self.r.SERVER], ["5.26.1", "all"])
            self.assertEqual(held, {"kalinka-web"})
            self.assertEqual(removed, {"kalinka-plugin-upnp"})
        for status in ("iU ", "iF ", "iiR"):
            with self.subTest(status=status), patch.object(
                self.r, "output", return_value=report.replace("ii ", status)
            ), self.assertRaisesRegex(SystemExit, "dpkg --audit"):
                self.r.inventory()

    def test_skipping_index_refresh_requires_current_indexes(self):
        index = self.root / "debian_InRelease"
        index.write_text("Valid-Until: Fri, 01 Jan 2021 00:00:00 UTC\n")
        for indexes in ([], [index]):
            with self.subTest(indexes=indexes), patch.dict(
                self.r.os.environ, {"NO_APT_UPDATE": "1"}
            ), patch.object(self.r, "output", return_value=""), patch.object(
                self.r.Path, "glob", return_value=indexes
            ), patch.object(
                self.r, "run"
            ) as run, self.assertRaisesRegex(
                SystemExit, "Refresh before repair"
            ):
                try:
                    self.r.apt_plan(self.root, {}, {}, {}, set())
                finally:
                    run.assert_not_called()

    def test_no_space_or_inodes(self):
        for blocks, inodes in [(0, 100000), (1000000, 0)]:
            limits = types.SimpleNamespace(
                f_frsize=4096, f_bavail=blocks, f_files=100000, f_favail=inodes
            )
            with patch.object(
                self.r.os, "statvfs", return_value=limits
            ), self.assertRaises(SystemExit):
                self.r.space(self.root, 100, 100)

    def test_renderer_must_overlap_the_staged_server(self):
        core = b"MIN_PROTOCOL_VERSION = 2\nPROTOCOL_VERSION = 3\n"
        header = b"constexpr uint32_t kMinRendererProtocolVersion = 3;\nconstexpr uint32_t kMaxRendererProtocolVersion = 4;\n"
        self.r.check_protocol(core, header)
        for bad in (b"", header.replace(b"= 3;", b"= 4;")):
            with self.assertRaises(SystemExit):
                self.r.check_protocol(core, bad)

    def test_sdk_repack_allows_new_zip_timestamps_but_rejects_changed_files(self):
        path = self.root / "sdk.whl"

        def repack(year, payload):
            with zipfile.ZipFile(path, "w") as wheel:
                entry = zipfile.ZipInfo("sdk/__init__.py", (year, 1, 1, 0, 0, 0))
                wheel.writestr(entry, payload)
            return self.r.sdk_contents(path)

        before = repack(2025, "original")
        archive = self.r.digest(path)
        self.assertEqual(before, repack(2026, "original"))
        self.assertNotEqual(archive, self.r.digest(path))
        self.assertNotEqual(before, repack(2026, "modified"))

    def test_wrong_python_version_leaves_start_guard_in_place(self):
        env = self.root / "venv"
        (env / "bin").mkdir(parents=True)
        (env / "bin/kalinka-server").touch()
        info = env / "lib/python3.13/site-packages/kalinka_server-1.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text("Name: kalinka-server\nVersion: 1\n")
        guard = self.root / "repair.conf"
        guard.write_text("guard")
        with patch.multiple(self.r, VENV=env, DROP_IN=guard), patch.object(
            self.r, "run"
        ) as run:
            with self.assertRaisesRegex(SystemExit, "wrong installed Python version"):
                self.r.install_runtime(self.root, {}, {self.name: ["2", "all", ""]})
            self.assertFalse(any(c.args[0] == "systemctl" for c in run.call_args_list))
            self.assertEqual(guard.read_text(), "guard")

    def test_failed_first_start_restores_guard_and_excludes_side_loaded_wheels(self):
        env = self.root / "venv"
        env.mkdir()
        guard = self.root / "repair.conf"
        guard.write_text("guard")

        def run(*cmd):
            if cmd[:2] == ("systemctl", "start"):
                root = self.root / "startup"
                self.assertIn(f"KALINKA_INSTALL_DIR={root}", guard.read_text())
                self.assertEqual((root / "venv").resolve(), env)
                self.assertFalse((root / "wheels").exists())
                raise OSError("cannot start")

        with patch.multiple(
            self.r, VENV=env, DROP_IN=guard, STATE=self.root, run=run
        ), patch.object(self.r, "check_environment"):
            with self.assertRaisesRegex(OSError, "cannot start"):
                self.r.install_runtime(self.root, {}, {})
        self.assertIn(
            f"ConditionPathExists=!{self.root}/attempt.json", guard.read_text()
        )

    def test_selection_rejects_unknown_duplicate_incomplete_and_invalid_assets(self):
        def asset(name):
            return {
                "name": name,
                "browser_download_url": "https://example.test/" + name,
                "digest": "sha256:" + "1" * 64,
            }

        server = asset("kalinka-server_5.26.1_all.deb")
        sdk = asset("kalinka-plugin-sdk_3.28.0_all.deb")
        plugin = asset("kalinka-plugin-localfiles_5.26.1_all.deb")
        wanted = {self.r.SERVER, self.r.SDK, "kalinka-plugin-localfiles"}
        for assets in [
            [server, sdk],
            [server, plugin],
            [server, sdk, plugin, plugin],
            [server, sdk, plugin, asset("extra_1.0.0_all.deb")],
            [server, sdk, plugin, asset("kalinka-plugin-sdk_3.29.0_all.deb")],
            [server, sdk, asset("kalinka-plugin-localfiles_5.26.0_all.deb")],
            [server, sdk, dict(plugin, digest=None)],
        ]:
            data = {"tag_name": "kalinka-v5.26.1", "assets": assets}
            with self.subTest(assets=assets), patch.object(
                self.r, "fetch", return_value=json.dumps([data])
            ), self.assertRaises(SystemExit):
                self.r.select("r", "web", "", wanted, "debian-13", "amd64")
        for state in ("draft", "prerelease"):
            with patch.object(
                self.r, "fetch", return_value=json.dumps(dict(data, **{state: True}))
            ), self.assertRaises(SystemExit):
                self.r.release("r", "kalinka-v", "kalinka-v5.26.1")

    def test_installed_or_unfinished_version_is_a_floor(self):
        for old, retained, reason in [
            ("5.27.0", None, "downgrade"),
            ("5.25.0", "5.27.0", "downgrade"),
            ("5.26.1", "5.26.1", "published bytes changed"),
        ]:
            with self.subTest(old=old, retained=retained), patch.multiple(
                self.r,
                STATE=self.root,
                CORE=self.root,
                server_id=lambda: "id",
                fingerprint=lambda: "status",
                inventory=lambda: ({self.name: [old, "all"]}, set(), set()),
                output=lambda *args: "amd64",
                select=lambda *args: {
                    self.name: ("package.deb", "url", ["5.26.1", "all", "a" * 64])
                },
            ), patch.object(self.r.subprocess, "call", return_value=1), patch.object(
                self.r, "run"
            ) as run:
                if retained:
                    self.r.save(
                        "attempt.json",
                        {
                            "identity": "id",
                            "packages": {self.name: [retained, "all", "b" * 64]},
                        },
                    )
                with self.assertRaisesRegex(SystemExit, reason):
                    self.r.repair(self.root, "r", "app", "", "debian-13")
                run.assert_not_called()

    def test_explicit_removal_even_if_dpkg_no_longer_knows_the_package(self):
        history = self.root / "history.log"
        history.write_text(
            "Start-Date: 2026-12-19  10:00:00\n"
            "Commandline: apt-get -o DPkg::Lock::Timeout=300 remove -y kalinka-plugin-upnp\n"
            "Remove: kalinka-plugin-upnp:all (5.26.1), kalinka-plugin-localfiles:all (5.26.1)\n\n"
        )
        self.assertEqual(
            self.r.explicit_removals(self.root, 0), {"kalinka-plugin-upnp"}
        )

    def test_bad_archive_or_control_fields_never_reaches_apt(self):
        for sha, fields, message in [
            ("1" * 64, [], "checksum mismatch"),
            (self.r.digest(self.deb), ["wrong", "1", "all"], "control fields"),
        ]:
            with self.subTest(message=message), patch.multiple(
                self.r,
                STATE=self.root,
                CORE=self.root,
                server_id=lambda: "id",
                fingerprint=lambda: "status",
                inventory=lambda: ({self.name: ["1", "all"]}, set(), set()),
                output=lambda *args: "amd64",
                fetch=lambda *args: None,
                deb_info=lambda p: fields,
                select=lambda *args: {
                    self.name: (self.deb.name, "url", ["1", "all", sha])
                },
            ), patch.object(self.r, "apt_plan") as plan, self.assertRaisesRegex(
                SystemExit, message
            ):
                try:
                    self.r.repair(self.root, "r", "app", "", "debian-13")
                finally:
                    plan.assert_not_called()

    def test_missing_wheel_fails_before_any_pip_or_service_call(self):
        with patch.object(self.r, "run") as run, self.assertRaisesRegex(
            SystemExit, "missing or duplicate"
        ):
            self.r.stage_wheels(
                self.root,
                {self.name: self.deb},
                {self.name: ["1", "all", ""]},
                "repo",
                {},
            )
        run.assert_called_once()
        self.assertEqual(run.call_args.args[:2], ("dpkg-deb", "-x"))

    def test_refused_simulation_cannot_fall_back_to_dpkg(self):
        import subprocess

        error = subprocess.CalledProcessError(
            100, ["apt-get"], output="incompatible dependencies"
        )
        with patch.dict(self.r.os.environ, {"NO_APT_UPDATE": "0"}), patch.object(
            self.r, "run"
        ) as run, patch.object(
            self.r, "output", side_effect=["", error]
        ), self.assertRaisesRegex(
            SystemExit, "refused"
        ):
            self.r.apt_plan(self.root, {self.name: self.deb}, {}, {}, set())
        self.assertEqual(
            [call.args for call in run.call_args_list],
            [(*self.r.APT, "update", "--error-on=any"), (*self.r.APT, "check")],
        )

    def test_a_bad_external_plugin_does_not_cost_a_good_one_its_dependencies(self):
        good, bad = Path("good.whl"), Path("unsupported.whl")
        with patch.object(
            self.r.subprocess, "call", side_effect=lambda cmd: int(bad in cmd)
        ), patch.object(self.r, "run") as run:
            self.r.download_wheels(
                ["pip", "download"], self.root / "wheels", [good, bad]
            )
        run.assert_called_once_with("pip", "download", good)

    def test_package_change_while_staging_does_not_stop_core(self):
        plan = {"actions": self.plan, "status": "previous"}
        with patch.object(self.r.sys, "stdin", io.StringIO(self.actions)), patch.object(
            self.r, "fingerprint", return_value="changed"
        ), patch.object(self.r, "run") as run, self.assertRaisesRegex(
            SystemExit, "state changed"
        ):
            self.r.prepare_runtime(self.root, plan)
        run.assert_not_called()
